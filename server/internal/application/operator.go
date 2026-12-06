package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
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
}

func operatorSnapshot(tx storage.Tx, now time.Time) (operatorContext, error) {
	var result operatorContext
	var err error
	result.Pickup, err = pickupSnapshot(tx, now)
	if err != nil {
		return result, err
	}
	result.Sessions, err = sessionReportsSnapshot(tx)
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

func operatorWait(row storage.OperatorRow, state State, now time.Time, current operatorContext) (*Wait, *string, *PickupDecision, error) {
	since := row.WaitSince
	if row.Status == "queued" && (row.WriterID == nil || row.WriterEndedAt != nil) {
		decision, err := pickupDecisionForState(storage.QueueProjection{ID: row.ID, ItemID: row.ItemID, RepositoryID: row.RepositoryID,
			Stage: row.Stage, ReadySince: row.ReadySince, RetryAt: row.RetryAt,
			DependencyWait: row.DependencyWait}, state, now, current.Pickup)
		if err != nil {
			return nil, nil, nil, err
		}
		var wait *Wait
		if !decision.Eligible {
			wait = &Wait{*decision.Reason, decision.Trigger}
		}
		return wait, since, &decision, nil
	}
	if present(row.BuildingRequestedAt) && !boolValue(row.WriterBuilding) && row.BlockedCount == 0 &&
		(row.Status == "running" || row.Status == "queued" || row.Status == "waiting_for_external") {
		reason := "Building capacity available; retry acquisition"
		if wait := buildingReason(current.Pickup.Capacity, current.Pickup.Rework, textValue(row.WriterID)); wait != nil {
			reason = *wait
		}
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
		if hold := current.Pickup.Holds[row.ID]; hold != "" {
			return &Wait{hold, "A Captain launches it or the hold expires"}, since, nil, nil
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

func operatorSummary(row storage.OperatorRow, now time.Time, current operatorContext) (OperatorSummary, error) {
	state, mode, err := decodeStoredState([]byte(row.StateJSON), true)
	if err != nil {
		return OperatorSummary{}, err
	}
	wait, waitSince, decision, err := operatorWait(row, state, now, current)
	if err != nil {
		return OperatorSummary{}, err
	}
	var outcome string
	var output *operatorOutput
	var revision *Revision
	var delivery *operatorDelivery
	if state.FinalOutput != nil {
		if state.FinalOutput.Report != nil {
			output = &operatorOutput{"report", state.FinalOutput.Report.Reference}
			outcome = "report_stored"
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
	var next *string
	if output == nil && wait == nil {
		value := ""
		switch row.Status {
		case "queued":
			value = "Next to run: a Captain dispatches a writer"
		case "running":
			value = "A worker is running the " + row.Stage + " stage"
			if state.Stopping != nil {
				value = "Stopping the worker"
			}
		default:
			status := strings.ReplaceAll(row.Status, "_", " ")
			if status != "" {
				status = strings.ToUpper(status[:1]) + status[1:]
			}
			value = status + "; the " + row.Stage + " stage resumes when it clears"
		}
		next = &value
	}
	if row.Goal == nil {
		return OperatorSummary{}, errors.New("Stored item goal is missing")
	}
	title := shortTitle(*row.Goal, 80)
	if present(row.DisplayTitle) {
		title = *row.DisplayTitle
	}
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
		writer = &operatorWriter{ID: row.WriterID, State: state, Runtime: row.WriterRuntime, EndedAt: row.WriterEndedAt,
			CaptainID: row.WriterCaptainID, SessionID: row.WriterSessionID, SessionURL: row.WriterSessionURL,
			LastProgressAt: row.WriterProgressAt, SessionLink: sessionTarget(textValue(row.WriterSessionURL),
				textValue(row.WriterRuntime), textValue(row.WriterSessionID), availability, present(row.WriterSessionURL)),
			ProgressNote: row.WriterProgressNote, Nonce: row.WriterNonce, CreatedAt: row.WriterCreatedAt,
			ConfirmedAt: row.WriterConfirmedAt, AbandonedAt: row.WriterAbandonedAt, Building: boolValue(row.WriterBuilding),
			BuildingRequestedAt: row.BuildingRequestedAt, SessionAvailability: availability}
	}
	blockedBy, err := blockingItems(row.DependencyWait)
	if err != nil {
		return OperatorSummary{}, err
	}
	var outcomeValue *string
	if outcome != "" {
		outcomeValue = &outcome
	}
	return OperatorSummary{
		ID: row.ID, ItemID: row.ItemID, Version: row.Version, Title: title, Goal: row.Goal,
		Priority: []string{"low", "normal", "urgent"}[priority], Label: row.Label, Target: state.Target,
		TargetBranch: row.TargetBranch, PublicationMode: mode, RepositoryID: row.RepositoryID,
		CreatedAt: row.CreatedAt, ActiveStartedAt: row.ActiveStartedAt, ActiveAgeSeconds: activeAge,
		StageStartedAt: stageStarted, Stage: row.Stage, Status: row.Status, RevisionRound: row.RevisionRound,
		LastAdvancedAt: row.LastAdvancedAt, LastProgressAt: row.UpdatedAt, WaitReason: waitReason, Pickup: decision,
		BlockedPrerequisiteCount: row.BlockedCount, BlockedBy: blockedBy, ResumeTrigger: trigger, NextAction: next,
		RetryAtMS: row.RetryAt, StageOwner: row.StageOwner, WaitSince: waitSince, WaitAgeSeconds: waitAge,
		PrimaryPRURL: state.PrimaryPR, PR: operatorPull(row), DuplicateCount: row.DuplicateCount, ClosedAt: closed,
		Outcome: outcomeValue, Output: output, OutputRevision: revision, Delivery: delivery, Deployment: deployment, Writer: writer,
	}, nil
}

func operatorValidator(tx storage.Tx, now time.Time, current operatorContext, request ConditionalRead, scouting map[string]any) (string, bool, error) {
	token, err := tx.OperatorChangeToken()
	if err != nil {
		return "", false, err
	}
	deadlines, err := tx.OperatorDeadlines(now.UnixMicro()/1000, timestamp(now.Add(-writerLaunchDelay)), timestamp(now.Add(-24*time.Hour)))
	if err != nil {
		return "", false, err
	}
	holds := make([]string, 0, len(current.Pickup.Holds))
	for id := range current.Pickup.Holds {
		holds = append(holds, id)
	}
	sort.Strings(holds)
	sessions := make([][3]string, 0, len(current.Sessions))
	for key, availability := range current.Sessions {
		sessions = append(sessions, [3]string{key.runtime, key.id, availability})
	}
	sort.Slice(sessions, func(i, j int) bool {
		for field := range sessions[i] {
			if sessions[i][field] != sessions[j][field] {
				return sessions[i][field] < sessions[j][field]
			}
		}
		return false
	})
	material, err := json.Marshal([]any{token, request.Path, request.Query,
		[]any{deadlines.Retry, deadlines.Ready, deadlines.Launch, deadlines.Closed}, holds,
		sessions, current.Pickup.Captains, scouting})
	if err != nil {
		return "", false, err
	}
	tag := `W/"` + contract.Digest(string(material)) + `"`
	expected := strings.TrimPrefix(tag, "W/")
	for _, value := range strings.Split(request.IfNoneMatch, ",") {
		value = strings.TrimPrefix(strings.TrimSpace(value), "W/")
		if value == "*" || value == expected {
			return tag, true, nil
		}
	}
	return tag, false, nil
}

func operatorFilters(request contract.OperatorQuery) (map[string]string, storage.OperatorFilter, error) {
	if request.Kind == "open" && (request.Outcome != nil || request.ClosedAfter != nil) {
		return nil, storage.OperatorFilter{}, &BadRequest{"outcome and closed_after apply only to closed executions"}
	}
	if request.Status != nil && Terminal(Status(*request.Status)) != (request.Kind == "closed") {
		return nil, storage.OperatorFilter{}, &BadRequest{"Status " + *request.Status + " is not a " + request.Kind + " status"}
	}
	filters := map[string]string{}
	names := []string{"repository", "label", "status", "stage", "outcome", "q"}
	values := []*string{request.Repository, request.Label, request.Status, request.Stage, request.Outcome, request.Query}
	for index, value := range values {
		if value != nil {
			filters[names[index]] = *value
		}
	}
	var closedAfter *string
	if request.ClosedAfter != nil {
		value := timestamp(request.ClosedAfter.UTC())
		closedAfter = &value
		filters["closed_after"] = value
	}

	return filters, storage.OperatorFilter{
		Repository: request.Repository, Label: request.Label, Status: request.Status,
		Stage: request.Stage, Outcome: request.Outcome, Query: request.Query,
		ClosedAfter: closedAfter,
	}, nil
}

func openOperatorKey(row storage.OperatorRow) *storage.OperatorCursor {
	rank := int64(1)
	if row.Status == "waiting_for_input" {
		rank = 0
	}
	return &storage.OperatorCursor{Rank: &rank, Stamp: row.CreatedAt, ID: row.ID}
}

func closedOperatorKey(row storage.OperatorRow) *storage.OperatorCursor {
	return &storage.OperatorCursor{Stamp: row.UpdatedAt, ID: row.ID}
}

// operatorCursor types a key validated by contract.DecodeCursor as
// [rank,] stamp, id.
func operatorCursor(key []any) (*storage.OperatorCursor, error) {
	if key == nil {
		return nil, nil
	}
	result := &storage.OperatorCursor{}
	if len(key) == 3 {
		rank, err := key[0].(json.Number).Int64()
		if err != nil {
			return nil, err
		}
		result.Rank, key = &rank, key[1:]
	}
	result.Stamp, result.ID = key[0].(string), key[1].(string)
	return result, nil
}

func operatorCursorKey(cursor storage.OperatorCursor) []any {
	if cursor.Rank != nil {
		return []any{*cursor.Rank, cursor.Stamp, cursor.ID}
	}
	return []any{cursor.Stamp, cursor.ID}
}

const operatorCandidateLimit = 2000

func operatorPage(tx storage.Tx, request contract.OperatorQuery, after *storage.OperatorCursor, filters map[string]string,
	filter storage.OperatorFilter) ([]storage.OperatorRow, *storage.OperatorCursor, error) {
	page, key := tx.OperatorOpenPage, openOperatorKey
	if request.Kind != "open" {
		page, key = tx.OperatorClosedPage, closedOperatorKey
	}
	var last *storage.OperatorCursor
	fullWindow := false
	if len(filters) > 0 {
		var keys []storage.OperatorCursor
		var err error
		if request.Kind == "open" {
			keys, err = tx.OperatorOpenCandidates(after, operatorCandidateLimit)
		} else {
			var floor *string
			if value, exists := filters["closed_after"]; exists {
				floor = &value
			}
			keys, err = tx.OperatorClosedCandidates(after, floor, operatorCandidateLimit)
		}
		if err != nil || len(keys) == 0 {
			return nil, nil, err
		}
		last, fullWindow = &keys[len(keys)-1], len(keys) == operatorCandidateLimit
	}
	rows, err := page(after, last, request.Limit+1, filter)
	if err != nil {
		return nil, nil, err
	}
	if len(rows) > request.Limit {
		return rows[:request.Limit], key(rows[request.Limit-1]), nil
	}
	if fullWindow {
		return rows, last, nil
	}
	return rows, nil, nil
}

func (a *App) OperatorList(ctx context.Context, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	filters, filter, err := operatorFilters(request)
	if err != nil {
		return response, err
	}
	scope := request.Kind
	if len(filters) > 0 {
		values := url.Values{}
		for name, value := range filters {
			values.Set(name, value)
		}
		scope += ":" + contract.Digest(values.Encode())
	}
	shape := []string{"stamp", "id"}
	if request.Kind == "open" {
		shape = []string{"rank", "stamp", "id"}
	}
	key, err := contract.DecodeCursor(request.Cursor, scope, shape)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	after, err := operatorCursor(key)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		rows, next, err := operatorPage(tx, request, after, filters, filter)
		if err != nil {
			return err
		}
		items := []OperatorSummary{}
		for _, row := range rows {
			item, err := operatorSummary(row, now, current)
			if err != nil {
				return err
			}
			items = append(items, item)
		}
		var cursor *string
		if next != nil {
			value, err := contract.EncodeCursor(scope, operatorCursorKey(*next))
			if err != nil {
				return err
			}
			cursor = &value
		}
		response.Body = map[string]any{"items": items, "next_cursor": cursor}
		return nil
	})
	return response, err
}

func operatorBrief(tx storage.Tx, itemID string) (*OperatorBrief, error) {
	criteria, links, err := tx.OperatorBrief(itemID)
	if err != nil {
		return nil, err
	}
	result := &OperatorBrief{}
	for _, field := range []struct {
		source *string
		target *any
	}{{criteria, &result.AcceptanceCriteria}, {links, &result.ContextLinks}} {
		var parsed any = []any{}
		if present(field.source) {
			parsed, _, err = contract.Decode([]byte(*field.source))
			if err != nil {
				return nil, err
			}
		}
		*field.target = parsed
	}
	return result, nil
}

func (a *App) OperatorItem(ctx context.Context, itemID string, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if _, err := tx.Item(itemID); err == storage.ErrNotFound {
			return &Missing{"Item not found"}
		} else if err != nil {
			return err
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		row, err := tx.OperatorCurrentItem(itemID)
		if err != nil {
			return err
		}
		item, err := operatorSummary(row, now, current)
		if err != nil {
			return err
		}
		brief, err := operatorBrief(tx, itemID)
		if err != nil {
			return err
		}
		item.OperatorBrief = brief
		response.Body = map[string]any{"item": item}
		return nil
	})
	return response, err
}

func outcomeCounts() map[string]int64 {
	return map[string]int64{"report_stored": 0, "draft_published": 0, "ready_for_check_in": 0, "checked_in": 0, "failed": 0, "cancelled": 0}
}

func (a *App) OperatorOverview(ctx context.Context, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		scouting, err := scoutStatus(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, scouting)
		if err != nil || response.NotModified {
			return err
		}
		open, err := tx.OperatorOpenCounts()
		if err != nil {
			return err
		}
		closures, err := tx.OperatorClosedCounts(timestamp(now.Add(-24 * time.Hour)))
		if err != nil {
			return err
		}
		oldest, err := tx.OperatorOldestQueue(now.UnixMicro() / 1000)
		if err != nil {
			return err
		}
		configuration, _, err := scoutSettings(tx)
		if err != nil {
			return err
		}
		needs, err := tx.ScoutNeedsOwner(configuration.RepositoriesJSON, 100)
		if err != nil {
			return err
		}
		sections := map[string]int64{"needs_you": 0, "running": 0, "waiting_on_checks": 0, "queued": 0, "blocked": 0}
		for _, row := range open {
			name := ""
			switch row.Status {
			case "queued":
				name = "queued"
				if row.Blocked {
					name = "blocked"
				}
			case "running":
				name = "running"
			case "waiting_for_input":
				name = "needs_you"
			case "waiting_for_external":
				name = "waiting_on_checks"
			default:
				return errors.New("Unsupported open execution status")
			}
			sections[name] += row.Count
		}
		closed := outcomeCounts()
		for name, count := range closures {
			closed[name] = count
		}
		for _, name := range []string{"report_stored", "draft_published", "ready_for_check_in", "checked_in"} {
			sections["delivered_24h"] += closed[name]
		}
		counts, ok := scouting["counts"].(map[string]int64)
		if !ok {
			return errors.New("Scout counts are not numeric")
		}
		sections["needs_you"] += counts["needs_owner"]
		var oldestStamp *string
		var age *int64
		if oldest != nil {
			moment := time.UnixMilli(*oldest).UTC()
			if moment.Year() < 1 || moment.Year() > 9999 {
				return errors.New("Queued time is outside datetime range")
			}
			stamp := timestamp(moment)
			oldestStamp = &stamp
			value := max(int64(0), (now.UnixMicro()/1000-*oldest)/1000)
			age = &value
		}
		response.Body = map[string]any{"issue_scout": scouting, "issue_scout_needs_owner": needs,
			"generated_at": timestamp(now), "sections": sections, "closed_24h": closed,
			"dispatch":            map[string]bool{"paused": current.Pickup.Capacity.Paused},
			"oldest_queued_since": oldestStamp, "oldest_queued_age_seconds": age}
		return nil
	})
	return response, err
}

func (a *App) OperatorGroup(ctx context.Context, label string, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	scope := "group:" + label
	key, err := contract.DecodeCursor(request.Cursor, scope, []string{"stamp", "id"})
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	after, err := operatorCursor(key)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		exists, err := tx.OperatorGroupExists(label)
		if err != nil {
			return err
		}
		if !exists {
			return &Missing{"No work items have this label"}
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		rows, err := tx.OperatorGroup(label, after, request.Limit+1)
		if err != nil {
			return err
		}
		var cursor *string
		if len(rows) > request.Limit {
			row := rows[request.Limit-1]
			value, err := contract.EncodeCursor(scope, []any{row.ItemCreatedAt, row.ItemID})
			if err != nil {
				return err
			}
			cursor, rows = &value, rows[:request.Limit]
		}
		closed, open, unknown := outcomeCounts(), int64(0), int64(0)
		var first, lastClosed, oldestOpen *string
		items := []OperatorSummary{}
		var sizes [2][]json.Number
		for _, row := range rows {
			item, err := operatorSummary(row, now, current)
			if err != nil {
				return err
			}
			items = append(items, item)
			if item.Outcome != nil {
				closed[*item.Outcome]++
			}
			if first == nil || row.ItemCreatedAt < *first {
				value := row.ItemCreatedAt
				first = &value
			}
			if Terminal(Status(row.Status)) {
				if lastClosed == nil || row.UpdatedAt > *lastClosed {
					value := row.UpdatedAt
					lastClosed = &value
				}
			} else {
				open++
				if oldestOpen == nil || row.CreatedAt < *oldestOpen {
					value := row.CreatedAt
					oldestOpen = &value
				}
			}
			if row.PRURL != nil && (row.PRAdditions == nil || row.PRDeletions == nil) {
				unknown++
			}
			for field, value := range []*storage.Number{row.PRAdditions, row.PRDeletions} {
				if value != nil {
					sizes[field] = append(sizes[field], json.Number(*value))
				}
			}
		}
		var totals [2]any
		for field, numbers := range sizes {
			totals[field], err = contract.SumNumbers(numbers)
			if err != nil {
				return err
			}
		}
		response.Body = map[string]any{"label": label, "items": items, "next_cursor": cursor,
			"rollup": map[string]any{"scope": "page", "items": len(rows), "open": open, "additions": totals[0], "deletions": totals[1],
				"size_unknown_count": unknown, "first_created_at": first, "last_closed_at": lastClosed,
				"oldest_open_since": oldestOpen, "outcomes": closed}}
		return nil
	})
	return response, err
}

var displayedSHA = regexp.MustCompile(`^[0-9a-f]{7,64}$`)

func appliedSHA(details map[string]any) *string {
	values := []any{details["candidate"], details["prevalidated_candidate"], details["reviewed_candidate"]}
	if pull, ok := contract.ObjectValues(details["pull"]); ok {
		values = append(values, pull["head_sha"])
	}
	for _, value := range values {
		if text, ok := value.(string); ok && displayedSHA.MatchString(text) {
			return &text
		}
	}
	return nil
}

func resultReason(details map[string]any) (*string, error) {
	parts := []string{}
	for _, field := range []string{"outcome", "issue"} {
		if value, exists := details[field]; exists && value != nil && value != "" {
			text, ok := value.(string)
			if !ok {
				return nil, errors.New("Result cause is not text")
			}
			parts = append(parts, reasonText(text, 40))
		}
	}
	checks := []string{}
	if value := details["local_checks"]; value != nil {
		entries, ok := value.([]any)
		if !ok {
			return nil, errors.New("Result local checks are not a list")
		}
		for _, entry := range entries {
			check, ok := contract.ObjectValues(entry)
			if !ok {
				return nil, errors.New("Result local check is not an object")
			}
			if check["outcome"] == "failed" {
				name, ok := check["name"].(string)
				if !ok {
					return nil, errors.New("Result local-check name is not text")
				}
				cause := ""
				if value := check["reason"]; value != nil && value != "" {
					reason, ok := value.(string)
					if !ok {
						return nil, errors.New("Result local-check reason is not text")
					}
					cause = ": " + reasonText(reason, 160)
				}
				checks = append(checks, "local check "+reasonText(name, 80)+" failed"+cause)
			}
		}
	}
	if len(checks) > 0 {
		parts = append(parts, reasonText(strings.Join(checks, "; "), 180))
	}
	if value := details["failure_reason"]; value != nil && value != "" {
		text, ok := value.(string)
		if !ok {
			return nil, errors.New("Result failure reason is not text")
		}
		parts = append(parts, reasonText(text, 140))
	}
	suffix := ""
	if sha := appliedSHA(details); sha != nil {
		if len(parts) > 0 {
			suffix = "; "
		}
		suffix += "at " + firstRunes(*sha, 12)
	}
	text := reasonText(strings.Join(parts, "; "), 400-len(suffix))
	if text == "" && suffix == "" {
		return nil, nil
	}
	result := text + suffix
	return &result, nil
}

func operatorTimelineEvent(row storage.OperatorEvent) (map[string]any, error) {
	var details map[string]any
	if present(row.Details) {
		value, _, err := contract.Decode([]byte(*row.Details))
		if err != nil {
			return nil, err
		}
		var ok bool
		details, ok = contract.ObjectValues(value)
		if !ok {
			return nil, errors.New("Timeline details are not an object")
		}
	}
	reason := row.Reason
	if row.Event == "result" && reason == nil {
		var err error
		reason, err = resultReason(details)
		if err != nil {
			return nil, err
		}
	}
	return map[string]any{"version": row.Version, "event": row.Event, "created_at": row.CreatedAt,
		"attempt_id": row.AttemptID, "stage": row.Stage, "status": row.Status, "from_stage": row.FromStage,
		"reason": reason, "answered_by": row.AnsweredBy, "candidate": appliedSHA(details), "pr_url": details["pr_url"]}, nil
}

func (a *App) OperatorTimeline(ctx context.Context, executionID string, request contract.OperatorQuery) (any, error) {
	scope := "timeline:" + executionID
	key, err := contract.DecodeCursor(request.Cursor, scope, []string{"version", "stamp"})
	if err != nil {
		return nil, &BadRequest{"Invalid cursor"}
	}
	var after *storage.OperatorEventCursor
	if key != nil {
		version, err := key[0].(json.Number).Int64()
		if err != nil {
			return nil, &BadRequest{"Invalid cursor"}
		}
		after = &storage.OperatorEventCursor{Version: version, Stamp: key[1].(string)}
	}
	var result any
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		execution, err := tx.OperatorExecution(executionID)
		if err == storage.ErrNotFound {
			return &Missing{"Execution not found"}
		}
		if err != nil {
			return err
		}
		previous, next, err := tx.OperatorRelatives(executionID)
		if err != nil {
			return err
		}
		links, err := tx.OperatorPrerequisites(executionID)
		if err != nil {
			return err
		}
		prerequisites := []map[string]any{}
		for _, link := range links {
			if link.Title == nil {
				return errors.New("Prerequisite title is missing")
			}
			prerequisites = append(prerequisites, map[string]any{"item_id": link.ItemID, "title": shortTitle(*link.Title, 80),
				"milestone": link.Milestone, "reason": link.Reason})
		}
		var question any
		if execution.Status == "waiting_for_input" {
			text, err := tx.OperatorQuestion(executionID, execution.Version)
			if err != nil {
				return err
			}
			if present(text) {
				question, _, err = contract.Decode([]byte(*text))
				if err != nil {
					return err
				}
			}
		}
		rows, err := tx.OperatorEvents(executionID, after, request.Limit+1)
		if err != nil {
			return err
		}
		var cursor *string
		if len(rows) > request.Limit {
			row := rows[request.Limit-1]
			value, err := contract.EncodeCursor(scope, []any{row.Version, row.CreatedAt})
			if err != nil {
				return err
			}
			cursor, rows = &value, rows[:request.Limit]
		}
		events := []map[string]any{}
		for _, row := range rows {
			event, err := operatorTimelineEvent(row)
			if err != nil {
				return err
			}
			events = append(events, event)
		}
		usage, err := usageProjection(tx, execution.ItemID, executionID)
		if err != nil {
			return err
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		item, err := operatorSummary(execution, now, current)
		if err != nil {
			return err
		}
		brief, err := operatorBrief(tx, execution.ItemID)
		if err != nil {
			return err
		}
		item.OperatorBrief = brief
		result = map[string]any{"item": item, "usage": usage, "attempt": execution.StageOwner,
			"previous_execution_id": previous, "next_execution_id": next, "prerequisites": prerequisites,
			"question": question, "events": events, "next_cursor": cursor}
		return nil
	})
	return result, err
}

func (a *App) MusterStatus(ctx context.Context, home *string) (any, error) {
	var result any
	now := a.Clock().UTC()
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		_, live, err := liveSnapshot(tx, now)
		if err != nil {
			return err
		}
		ids := make([]string, 0, len(live))
		for id := range live {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		captains := []map[string]any{}
		for _, id := range ids {
			row := live[id]
			captains = append(captains, map[string]any{"id": row.ID, "session_ref": row.SessionRef,
				"state": row.State, "heartbeat_at": row.HeartbeatAt})
		}
		writers, err := tx.MusterWriters()
		if err != nil {
			return err
		}
		rows, err := tx.ReconcilerHeartbeats()
		if err != nil {
			return err
		}
		reconcilers := []map[string]any{}
		for _, row := range rows {
			stamp, err := time.Parse(time.RFC3339Nano, row.LastSeen)
			if err != nil {
				return err
			}
			seconds := elapsedSeconds(now, stamp)
			var age any = seconds
			if seconds <= 0 {
				age = int64(0)
			}
			reconcilers = append(reconcilers, map[string]any{"runner_id": row.RunnerID, "last_seen": row.LastSeen,
				"age_seconds": age, "stale": seconds >= observationStaleDelay.Seconds()})
		}
		settings, err := tx.DispatchSettings()
		if err != nil {
			return err
		}
		result = map[string]any{"status": "ok", "identity": map[string]any{"home": home},
			"captains": captains, "writers": writers, "reconcilers": reconcilers,
			"dispatch_paused": settings.Paused, "observed_at": automaticISO(now)}
		return nil
	})
	return result, err
}
