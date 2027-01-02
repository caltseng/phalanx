package application

import (
	"encoding/json"
	"errors"
	"fmt"
	"github.com/caltseng/phalanx/server/internal/storage"
	"slices"
	"strings"
	"time"
)

type ConditionalRead struct {
	Path, Query, IfNoneMatch string
}

type OperatorResponse struct {
	Body        any
	ETag        string
	NotModified bool
}

type operatorContext struct {
	Pickup   pickupContext
	Sessions map[sessionKey]string
	// Titles holds prerequisite titles and blockers for the rows being summarized; missing ones fall back.
	Titles map[string]operatorUpstream
	// Dispatch ranks eligible queued executions in Captain pickup order.
	Dispatch map[string]operatorDispatch
}

func operatorSnapshot(tx storage.Tx, now time.Time) (operatorContext, error) {
	var result operatorContext
	var err error
	result.Pickup, err = pickupSnapshot(tx, now)
	if err != nil {
		return result, err
	}
	if result.Sessions, err = sessionReportsSnapshot(tx); err != nil {
		return result, err
	}
	result.Dispatch = map[string]operatorDispatch{}
	var eligible []string
	err = tx.VisitDispatchQueue(now.UnixMilli(), func(row storage.QueueProjection) (bool, error) {
		decision, err := pickupDecision(row, now, result.Pickup)
		if err == nil && decision.Eligible {
			eligible = append(eligible, row.ID)
		}
		return true, err
	})
	for index, id := range eligible {
		result.Dispatch[id] = operatorDispatch{index + 1, len(eligible)}
	}
	return result, err
}

func nullableTextEqual(first, second *string) bool {
	return first == nil && second == nil || first != nil && second != nil && *first == *second
}

func boolValue(value *bool) bool { return value != nil && *value }

func automaticISO(value time.Time) string {
	layout := "2006-01-02T15:04:05"
	if value.Nanosecond() != 0 {
		layout += ".000000"
	}
	return value.Format(layout + "-07:00")
}

func operatorWait(row storage.OperatorRow, state State, now time.Time, current operatorContext,
	dependencies []operatorDependency) (*Wait, *string, *PickupDecision, error) {
	since := row.WaitSince
	if monitoringQuarantine(state) {
		return state.Soak.wait(now), since, nil, nil
	}
	if state.Wait != nil && (state.Stopping != nil || state.PendingOutput != nil ||
		state.Status == WaitingForExternal && state.ExternalHold != nil) {
		return state.Wait, since, nil, nil
	}
	writerless := row.WriterID == nil || row.WriterEndedAt != nil
	if hold := current.Pickup.Holds[row.ID]; hold != "" && !(row.Status == "queued" && writerless) {
		return &Wait{hold, "A Captain releases the hold, records another action or the version changes"}, since, nil, nil
	}
	if row.Status == "queued" && writerless {
		decision, err := pickupDecisionForState(storage.QueueProjection{ID: row.ID, ItemID: row.ItemID, RepositoryID: row.RepositoryID,
			Stage: row.Stage, ReadySince: row.ReadySince, RetryAt: row.RetryAt,
			DependencyWait: row.DependencyWait}, state, now, current.Pickup)
		if err != nil {
			return nil, nil, nil, err
		}
		var wait *Wait
		if !decision.Eligible {
			reason := *decision.Reason
			if decision.Code == "dependency" && len(dependencies) > 0 {
				reason = dependencyWaitText(dependencies)
			}
			wait = &Wait{reason, decision.Trigger}
		}
		return wait, since, &decision, nil
	}
	if present(row.BuildingRequestedAt) && !boolValue(row.WriterBuilding) && row.BlockedCount == 0 &&
		(row.Status == "running" || row.Status == "queued" || row.Status == "waiting_for_external") {
		reason := current.Pickup.buildingWait(*row.BuildingRequestedAt, textValue(row.WriterID))
		return &Wait{reason, "The same writer retries `work capacity building` before any rework"}, since, nil, nil
	}
	if row.Stage == "delivery" && row.Status == "waiting_for_external" {
		if boolValue(row.WriterBuilding) {
			return &Wait{"Writer is building or reviewing PR rework", "The writer commits reviewed work and releases Building for publication"}, since, nil, nil
		}
		if present(row.HandoffHead) && !nullableTextEqual(row.PRHeadSHA, row.HandoffHead) {
			return &Wait{"Awaiting publication handoff " + *row.HandoffHead,
				"Publish the reviewed head, review a superseding head, or stop and withdraw the writer"}, since, nil, nil
		}
	}
	if state.Wait != nil {
		return state.Wait, since, nil, nil
	}
	if row.BlockedCount > 0 {
		if len(dependencies) > 0 {
			return &Wait{dependencyWaitText(dependencies), "Prerequisite milestone"}, since, nil, nil
		}
		noun := "prerequisites"
		if row.BlockedCount == 1 {
			noun = "prerequisite"
		}
		return &Wait{fmt.Sprintf("Waiting for %d %s", row.BlockedCount, noun), "Prerequisite milestone"}, since, nil, nil
	}
	if row.Status == "queued" {
		if current.Pickup.Capacity.Paused {
			return &Wait{"Dispatch is paused", "The owner resumes dispatch"}, since, nil, nil
		}
		if row.RetryAt != nil && *row.RetryAt > now.UnixMicro()/1000 {
			at := time.UnixMilli(*row.RetryAt).UTC()
			if at.Year() < 1 || at.Year() > 9999 {
				return nil, nil, nil, errors.New("Retry time is outside datetime range")
			}
			return &Wait{"Retry scheduled for " + automaticISO(at), "The retry delay elapses"}, since, nil, nil
		}
	}
	if row.Status == "running" && state.Stopping == nil && present(row.WriterID) &&
		row.WriterEndedAt == nil && row.WriterConfirmedAt == nil {
		if row.WriterNonce == nil || row.WriterCreatedAt == nil {
			return nil, nil, nil, errors.New("Unconfirmed writer has no nonce or creation time")
		}
		wait, err := launchWait(*row.WriterID, *row.WriterNonce, *row.WriterCreatedAt, now)
		return wait, row.WriterCreatedAt, nil, err
	}
	return nil, since, nil, nil
}

func textValue(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func operatorPull(row storage.OperatorRow) *operatorPR {
	if row.PRURL == nil {
		return nil
	}
	state := row.PRState
	if boolValue(row.PRMerged) {
		merged := "merged"
		state = &merged
	}
	var ci *string
	if nullableTextEqual(row.PRCIHeadSHA, row.PRHeadSHA) {
		ci = row.PRCI
	}
	return &operatorPR{row.PRURL, row.PRNumber, state, row.PRDraft, row.PRHeadSHA, ci, row.PRAdditions, row.PRDeletions}
}

// blockingItems lists the upstream item ids of a persisted dependency wait, in stored order.
func blockingItems(wait *string) ([]string, error) {
	result := []string{}
	if wait == nil {
		return result, nil
	}
	var links []unmet
	if err := json.Unmarshal([]byte(*wait), &links); err != nil {
		return nil, err
	}
	for _, link := range links {
		if !slices.Contains(result, link.UpstreamID) {
			result = append(result, link.UpstreamID)
		}
	}
	return result, nil
}

func itemTitle(display *string, goal string) string {
	if present(display) {
		return *display
	}
	return shortTitle(goal, 80)
}

func operatorSummary(row storage.OperatorRow, now time.Time, current operatorContext, cancelled *cancellation) (OperatorSummary, error) {
	state, mode, err := decodeStoredState([]byte(row.StateJSON), true)
	if err != nil {
		return OperatorSummary{}, err
	}
	dependencies, err := operatorDependencies(row.DependencyWait, current.Titles)
	if err != nil {
		return OperatorSummary{}, err
	}
	wait, waitSince, decision, err := operatorWait(row, state, now, current, dependencies)
	if err != nil {
		return OperatorSummary{}, err
	}
	var outcome string
	var output *operatorOutput
	var revision *Revision
	var delivery *operatorDelivery
	var resolvedFlakyFlag *string
	if state.FinalOutput != nil {
		if state.FinalOutput.Report != nil {
			output = &operatorOutput{"report", state.FinalOutput.Report.Reference}
			resolvedFlakyFlag = state.FinalOutput.Report.ResolvedFlakyFlag
			outcome = "report_stored"
			if state.FinalOutput.Report.VerifiedNoChange {
				outcome = "no_change"
			}
		} else {
			pr := state.FinalOutput.PR
			output, revision, outcome = &operatorOutput{"pr", pr.URL}, &pr.Revision, "ready_for_check_in"
			if pr.Draft {
				outcome = "draft_published"
			}
			if present(pr.MergeCommit) {
				outcome = "checked_in"
				delivery = &operatorDelivery{true, pr.MergeCommit, pr.MergeMethod, pr.MergedAt}
			}
		}
		if row.Status != "completed" {
			outcome = row.Status
		}
	}
	if row.Goal == nil {
		return OperatorSummary{}, errors.New("Stored item goal is missing")
	}
	title := itemTitle(row.DisplayTitle, *row.Goal)
	priority := row.QueuePriority
	if priority < 0 {
		priority += 3
	}
	if priority < 0 || priority >= 3 {
		return OperatorSummary{}, errors.New("Stored queue priority is outside display range")
	}
	var activeAge, waitAge *int64
	var stageStarted *string
	if present(row.ActiveStartedAt) {
		started, err := time.Parse(time.RFC3339Nano, *row.ActiveStartedAt)
		if err != nil {
			return OperatorSummary{}, err
		}
		stop := now
		if output != nil {
			stop, err = time.Parse(time.RFC3339Nano, row.UpdatedAt)
			if err != nil {
				return OperatorSummary{}, err
			}
		}
		age := max(int64(0), int64(elapsedSeconds(stop, started)))
		activeAge = &age
		stage := max(row.LastAdvancedAt, *row.ActiveStartedAt)
		stageStarted = &stage
	}
	if present(waitSince) {
		started, err := time.Parse(time.RFC3339Nano, *waitSince)
		if err != nil {
			return OperatorSummary{}, err
		}
		age := max(int64(0), int64(elapsedSeconds(now, started)))
		waitAge = &age
	}
	var waitReason, trigger *string
	if wait != nil {
		waitReason, trigger = &wait.Reason, &wait.Trigger
	}
	var closed *string
	if output != nil {
		closed = &row.UpdatedAt
	}
	var deployment json.RawMessage
	if present(row.DeploymentJSON) {
		deployment = json.RawMessage(*row.DeploymentJSON)
	}
	var writer *operatorWriter
	if row.WriterID != nil {
		state := row.WriterState
		if present(row.WriterEndedAt) {
			value := "ended"
			state = &value
		}
		availability := current.Sessions[recordedSessionKey(textValue(row.WriterSessionID), textValue(row.WriterRuntime))]
		if availability == "" {
			availability = "unverified"
		}
		building := boolValue(row.WriterBuilding)
		buildingBlocked := buildingRequestBlocked(current.Pickup.Capacity, *row.WriterID, building, row.BuildingRequestedAt)
		writer = &operatorWriter{Name: writerSessionName(*row.Goal), ID: row.WriterID, State: state, Runtime: row.WriterRuntime, EndedAt: row.WriterEndedAt,
			CaptainID: row.WriterCaptainID, SessionID: row.WriterSessionID, SessionURL: row.WriterSessionURL,
			LastProgressAt: row.WriterProgressAt, SessionLink: sessionTarget(textValue(row.WriterSessionURL),
				textValue(row.WriterRuntime), textValue(row.WriterSessionID), availability, present(row.WriterSessionURL)),
			ProgressNote: row.WriterProgressNote, Nonce: row.WriterNonce, CreatedAt: row.WriterCreatedAt,
			ConfirmedAt: row.WriterConfirmedAt, AbandonedAt: row.WriterAbandonedAt, Building: building,
			BuildingRequestedAt: row.BuildingRequestedAt, BuildingBlocked: buildingBlocked, SessionAvailability: availability}
	}
	blockedBy, err := blockingItems(row.DependencyWait)
	if err != nil {
		return OperatorSummary{}, err
	}
	var outcomeValue *string
	if outcome != "" {
		outcomeValue = &outcome
	}
	var readySince *string
	if row.Status == "queued" && row.ReadySince != nil {
		value := timestamp(time.UnixMilli(*row.ReadySince).UTC())
		readySince = &value
	}
	var next *string
	var step *operatorNextStep
	var dispatch *operatorDispatch
	terminal := row.Status == "completed" || row.Status == "failed" || row.Status == "cancelled"
	if output == nil && (!terminal || state.Stopping != nil) {
		since := waitSince
		if since == nil && row.BlockedCount == 0 && readySince != nil && *readySince <= timestamp(now) {
			since = readySince
		}
		value := operatorNextStepFor(row, state, decision, dependencies, current, writer, since)
		step, next = &value, &value.Action
		if slot, ok := current.Dispatch[row.ID]; ok && decision != nil && decision.Eligible {
			dispatch = &slot
		}
	}
	var handoff *handoffView
	if record, exists := current.Pickup.Handoffs[row.ID]; exists {
		handoff = record.view()
	}
	return OperatorSummary{
		ID: row.ID, ItemID: row.ItemID, Version: row.Version, Title: title, Goal: row.Goal,
		Priority: []string{"low", "normal", "urgent"}[priority], Label: row.Label, Target: state.Target,
		TargetBranch: row.TargetBranch, PublicationMode: mode, RepositoryID: row.RepositoryID,
		CreatedAt: row.CreatedAt, ActiveStartedAt: row.ActiveStartedAt, ActiveAgeSeconds: activeAge,
		ItemCreatedAt: row.ItemCreatedAt, ItemActiveStartedAt: row.ItemActiveStartedAt,
		StageStartedAt: stageStarted, Stage: row.Stage, Status: row.Status, RevisionRound: row.RevisionRound,
		LastAdvancedAt: row.LastAdvancedAt, LastProgressAt: row.UpdatedAt, WaitReason: waitReason, Pickup: decision,
		BlockedPrerequisiteCount: row.BlockedCount, BlockedBy: blockedBy, Dependencies: dependencies,
		ResumeTrigger: trigger, FinalizationStalled: row.FinalizationStalled, NextAction: next, NextStep: step, Dispatch: dispatch,
		RetryAtMS: row.RetryAt, ReadySince: readySince, StageOwner: row.StageOwner, WaitSince: waitSince, WaitAgeSeconds: waitAge,
		PrimaryPRURL: state.PrimaryPR, PR: operatorPull(row), DuplicateCount: row.DuplicateCount, ClosedAt: closed,
		Outcome: outcomeValue, Cancellation: cancelled, Output: output, OutputRevision: revision, ResolvedFlakyFlag: resolvedFlakyFlag,
		Delivery: delivery, Deployment: deployment, Writer: writer, Handoff: handoff, Soak: activeQuarantine(state),
	}, nil
}

// noneMatch reports whether an If-None-Match value matches tag by weak comparison (RFC 9110
// section 13.1.2): a lone "*" or any listed entity tag with the same opaque value. A value that
// is not entirely valid syntax never matches.
func noneMatch(header, tag string) bool {
	rest := strings.Trim(header, " \t")
	if rest == "*" {
		return true
	}
	opaque, matched, members := strings.TrimPrefix(tag, "W/"), false, 0
	for {
		rest = strings.TrimLeft(rest, " \t")
		for rest != "" && rest[0] == ',' {
			rest = strings.TrimLeft(rest[1:], " \t")
		}
		if rest == "" {
			return matched && members > 0
		}
		rest = strings.TrimPrefix(rest, "W/")
		if rest == "" || rest[0] != '"' {
			return false
		}
		end := strings.IndexByte(rest[1:], '"')
		if end < 0 {
			return false
		}
		matched, members = matched || rest[:end+2] == opaque, members+1
		rest = strings.TrimLeft(rest[end+2:], " \t")
		if rest != "" && rest[0] != ',' {
			return false
		}
	}
}
