package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	mergeOutsideCheckInTarget  = "merge_outside_check_in_target"
	mergeAfterExecutionStopped = "merge_after_execution_stopped"
)

type observedPullPayload struct {
	*contract.ObservedPull
	URL string `json:"url"`
}

type observationPayload struct {
	PR             *observedPullPayload `json:"pr"`
	Checks         *string              `json:"checks"`
	CheckReasons   []string             `json:"check_reasons"`
	Feedback       []string             `json:"feedback"`
	MergedBranch   bool                 `json:"merged_branch"`
	TargetBase     *string              `json:"target_base"`
	Deployment     *contract.Deployment `json:"deployment"`
	DuplicateCount *json.Number         `json:"duplicate_count"`
}

func observationStorage(request contract.Observation, url string, targetBase *string) observationPayload {
	payload := observationPayload{Checks: request.Checks, CheckReasons: request.CheckReasons, Feedback: request.Feedback,
		MergedBranch: request.MergedBranch, TargetBase: targetBase, Deployment: request.Deployment, DuplicateCount: request.DuplicateCount}
	if request.PR != nil {
		payload.PR = &observedPullPayload{ObservedPull: request.PR, URL: url}
	}
	return payload
}

func (a *App) RecordObservation(ctx context.Context, itemID, executionID string, request contract.Observation) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = a.recordObservation(tx, itemID, executionID, request)
		return err
	})
	return result, err
}

func (a *App) recordObservation(tx storage.Tx, itemID, executionID string, request contract.Observation) (any, error) {
	row, err := executionRow(tx, itemID, executionID)
	if err != nil {
		return nil, err
	}
	state, err := readState(row.State)
	if err != nil {
		return nil, err
	}
	var output *PullRequest
	if state.FinalOutput != nil {
		output = state.FinalOutput.PR
	}
	completedReady := state.Status == Completed && state.Stage == Delivery && state.Target == ReadyTarget &&
		state.ReadyRevision != nil && output != nil && !output.Draft && sameText(state.PrimaryPR, &output.URL) &&
		(!present(output.MergeCommit) || request.PR != nil && request.PR.Merged &&
			sameText(request.PR.MergeCommit, output.MergeCommit) && request.PR.HeadSHA == output.Revision.Head)
	stopped := state.Status == Failed || state.Status == Cancelled
	if stopped && (!present(state.PrimaryPR) || request.PR == nil || request.PR.State != "closed" || request.Deployment != nil) {
		return nil, &Conflict{"Failed or cancelled executions only accept closure observations for their primary PR"}
	}
	if !stopped && state.FinalOutput != nil && (!completedReady || request.Deployment != nil) &&
		(state.Status != Completed || request.Deployment == nil || request.PR == nil || output == nil ||
			!sameText(output.MergeCommit, &request.Deployment.Commit) || output.Revision.Head != request.PR.HeadSHA) {
		return nil, &Conflict{"Closed executions only accept ready-PR or delivered deployment observations"}
	}
	if completedReady && request.PR == nil {
		return nil, &Conflict{"A completed ready execution requires its primary PR observation"}
	}
	if request.ObservedAt.After(a.Clock().UTC().Add(5 * time.Minute)) {
		return nil, &Conflict{"observed_at is in the future"}
	}
	url, head := "", ""
	targetBase := request.TargetBase
	if request.PR != nil {
		item, err := tx.Item(itemID)
		if err != nil {
			return nil, err
		}
		var body struct {
			TargetBranch *string `json:"target_branch"`
		}
		if err := json.Unmarshal([]byte(item.Request), &body); err != nil {
			return nil, err
		}
		repository, err := tx.Repository(item.RepositoryID)
		if err != nil {
			return nil, err
		}
		name := githubRepository(repository.Remote)
		if name == nil {
			return nil, &Conflict{"GitHub observations require a registered github.com remote"}
		}
		url = "https://github.com/" + *name + "/pull/" + string(request.PR.Number)
		if output != nil && !strings.EqualFold(output.URL, url) {
			return nil, &Conflict{"Observation must describe the delivered PR"}
		}
		if present(state.PrimaryPR) && !strings.EqualFold(*state.PrimaryPR, url) {
			return nil, &Conflict{"The PR must be the item's primary PR"}
		}
		if present(state.PrimaryPR) {
			url = *state.PrimaryPR
		}
		if !stopped && request.PR.HeadRef != itemBranch(itemID) {
			if state.Stage != Delivery || !present(state.PrimaryPR) {
				return nil, &Conflict{"The PR head branch must be the item branch before primary PR registration"}
			}
			expected := state.Candidate
			handoff, err := tx.Handoff(executionID)
			if err != nil {
				return nil, err
			}
			if present(handoff) {
				expected = handoff
			}
			// Completed ready PRs retain the existing verified-descendant merge path.
			descendant := completedReady && request.PR.Merged && output != nil &&
				sameText(request.PR.MergedHeadAncestor, &output.Revision.Head)
			if !present(expected) || request.PR.HeadSHA != *expected && !descendant {
				return nil, &Conflict{"A non-item branch requires the primary PR's current candidate or publication handoff head"}
			}
		}
		head = request.PR.HeadSHA
		if present(body.TargetBranch) {
			targetBase = body.TargetBranch
		}
		if request.Deployment != nil && request.PR.BaseRef != *targetBase {
			return nil, &Conflict{"Deployment must describe a merge into the item's target branch"}
		}
	}
	text, err := contract.Canonical(observationStorage(request, url, targetBase))
	if err != nil {
		return nil, err
	}
	stamp := timestamp(request.ObservedAt.UTC())
	latest, err := tx.LatestObservationTime(executionID)
	if err != nil {
		return nil, err
	}
	flagMerge := request.PR != nil && request.PR.Merged && request.PR.State == "closed" &&
		present(request.PR.MergeCommit) && sameText(state.PrimaryPR, &url)
	outsideTarget := state.Target != MergedTarget
	if flagMerge && (stopped || completedReady) {
		alreadyObserved, err := tx.HasObservedPRMerge(executionID, url)
		if err != nil {
			return nil, err
		}
		if alreadyObserved {
			outsideTarget = false
			flagMerge = !stopped
		}
	}
	recorded, err := tx.RecordObservation(executionID, url, head, contract.Digest(text), row.Version, stamp, text)
	if err != nil {
		return nil, err
	}
	if flagMerge {
		if stopped && stamp >= row.UpdatedAt {
			closedAt, err := time.Parse(time.RFC3339Nano, row.UpdatedAt)
			if err != nil {
				return nil, err
			}
			// Second-precision timestamps alone cannot rule out a merge after a stop in the same second.
			if request.PR.MergedAt != nil && request.PR.MergedAt.Nanosecond() == 0 {
				closedAt = closedAt.Truncate(time.Second)
			}
			if request.PR.MergedAt == nil || !request.PR.MergedAt.Before(closedAt) {
				if err := raiseMergeFlag(tx, storage.FlagRecord{
					Kind: mergeAfterExecutionStopped, ItemID: itemID, ExecutionID: executionID,
					Reason:    fmt.Sprintf("%s was found merged after execution for %s was %s", url, itemID, state.Status),
					Recovery:  "Review the merged PR and decide how to handle the stopped work; the execution was not changed",
					FirstSeen: stamp, UpdatedAt: stamp,
				}); err != nil {
					return nil, err
				}
			}
		}
		covered := false
		if stopped || completedReady {
			covered, err = mergeCoveredBySuccessor(tx, itemID, executionID,
				&observedPullPayload{ObservedPull: request.PR, URL: url})
			if err != nil {
				return nil, err
			}
		}
		if outsideTarget && !covered {
			if err := raiseMergeFlag(tx, storage.FlagRecord{
				Kind: mergeOutsideCheckInTarget, ItemID: itemID, ExecutionID: executionID,
				Reason:    fmt.Sprintf("%s was observed merged at head %s; the execution target at reconciliation was %s", url, head, state.Target),
				Recovery:  "Verify the owner authorized the merge; this observation does not establish who merged the PR",
				FirstSeen: stamp, UpdatedAt: stamp,
			}); err != nil {
				return nil, err
			}
		}
		if err := flagUnreviewedMerge(tx, itemID, executionID, url, request.PR, stamp, covered); err != nil {
			return nil, err
		}
	}
	checked := false
	if head != "" {
		checked, err = tx.HasLocalChecks(executionID, head)
		if err != nil {
			return nil, err
		}
	}
	if !stopped && request.PR != nil && (latest == nil || stamp >= *latest || request.PR.Merged) {
		if err := a.advanceObservation(tx, itemID, row, state, url, request, *targetBase, stamp); err != nil {
			return nil, err
		}
	}
	return map[string]any{"recorded": recorded, "local_checks_recorded": checked}, nil
}

func mergeCoveredBySuccessor(tx storage.Tx, itemID, executionID string, observed *observedPullPayload) (bool, error) {
	rows, err := tx.Executions(itemID)
	if err != nil {
		return false, err
	}
	successors := make(map[string]storage.Execution)
	for _, row := range rows {
		if row.PreviousID != nil {
			successors[*row.PreviousID] = row
		}
	}
	for row, ok := successors[executionID]; ok; row, ok = successors[row.ID] {
		state, err := readState(row.State)
		if err != nil {
			return false, err
		}
		if state.Stage != Delivery || state.Status != Completed || state.Target != MergedTarget ||
			state.FinalOutput == nil || state.FinalOutput.PR == nil {
			continue
		}
		pr := state.FinalOutput.PR
		if !sameText(state.PrimaryPR, &pr.URL) || !present(pr.MergeCommit) || !present(pr.MergedAt) {
			continue
		}
		if observed != nil && (pr.URL != observed.URL || pr.Revision.Head != observed.HeadSHA ||
			!sameText(pr.MergeCommit, observed.MergeCommit)) {
			continue
		}
		matched, err := tx.HasObservedExactPRMerge(executionID, pr.URL, pr.Revision.Head, *pr.MergeCommit)
		if err != nil {
			return false, err
		}
		if !matched {
			continue
		}
		mergedAt, err := time.Parse(time.RFC3339Nano, *pr.MergedAt)
		if err != nil {
			return false, err
		}
		approved, uncertain, err := preMergeApproval(tx, row.ID, pr.URL, pr.Revision.Head, mergedAt)
		if err != nil || (approved && !uncertain) {
			return approved && !uncertain, err
		}
	}
	return false, nil
}

func (a *App) advanceObservation(tx storage.Tx, itemID string, row storage.Execution, state State, url string,
	body contract.Observation, targetBase, stamp string) error {
	pull := body.PR
	if state.Stage != Delivery || !sameText(state.PrimaryPR, &url) ||
		state.Stopping != nil && !(pull.Merged && pull.BaseRef == targetBase) ||
		state.PendingOutput != nil || pull.Merged && (pull.State != "closed" || !present(pull.MergeCommit)) {
		return nil
	}
	mergedAt, err := observedMergedAt(pull)
	if err != nil {
		return err
	}
	pr := &PullRequest{URL: url, Revision: Revision{pull.HeadSHA, pull.BaseSHA}, Draft: pull.Draft,
		Closed: pull.State == "closed", MergeMethod: pull.MergeMethod, MergedAt: mergedAt}
	if pull.Merged {
		pr.MergeCommit = pull.MergeCommit
	}
	ready := pull.State == "open" && !pull.Draft && pull.Mergeable != nil && *pull.Mergeable &&
		len(body.Feedback) == 0 && body.Checks != nil && (*body.Checks == "satisfied" || *body.Checks == "not_configured")
	options := DecisionOptions{Evidence: Evidence{PR: pr, PRReady: ready, OffBase: pull.BaseRef != targetBase,
		MergedHeadAncestor: pull.MergedHeadAncestor}}
	next, err := Decide(state, PRObserved, options)
	if err != nil {
		return err
	}
	if !pull.Merged && (next.ReadyRevision != nil || Terminal(next.Status)) {
		superseded, err := readinessSuperseded(tx, row.ID, pull.HeadSHA)
		if err != nil {
			return err
		}
		if superseded {
			return a.revokeReadiness(tx, itemID, row, state)
		}
	}
	first, err := contract.Canonical(state)
	if err != nil {
		return err
	}
	second, err := contract.Canonical(next)
	if err != nil || first == second {
		return err
	}
	details := map[string]any{"pr": url, "pr_state": pull.State, "head": pull.HeadSHA, "observed_at": stamp}
	if pull.Merged {
		details["pr_state"] = "merged"
	}
	if next.Status == WaitingForInput {
		action := "Reply so the writer reopens it and resumes delivery, or cancel the item. Phalanx never opens a replacement PR"
		if pr.MergeCommit != nil {
			action = "A merge can't be undone. Rerun the item to deliver into " + targetBase + ", or cancel it"
		}
		details["question"] = map[string]any{"prompt": next.Wait.Reason + ". " + action + ".",
			"handoff": fmt.Sprintf("Item branch %s, head %s", itemBranch(itemID), pull.HeadSHA)}
	}
	if pr.MergeCommit != nil && Terminal(next.Status) {
		details["merge_commit"] = *pr.MergeCommit
		if state.Candidate != nil && *state.Candidate != pull.HeadSHA {
			details["head_drift"] = "Merged head differs from the recorded candidate " + *state.Candidate
		}
	}
	attempt, err := tx.OpenAttempt(row.ID)
	if err != nil {
		return err
	}
	updated, err := a.apply(tx, itemID, row, state, PRObserved, details, options, attempt, nil)
	if err != nil {
		return err
	}
	after, err := readState(updated.State)
	if err != nil {
		return err
	}
	if Terminal(after.Status) {
		return tx.EndWriters(row.ID, executionEndReason(after.Status), timestamp(a.Clock()))
	}
	return nil
}

func readinessSuperseded(tx storage.Tx, executionID, head string) (bool, error) {
	handoff, err := tx.Handoff(executionID)
	if err != nil {
		return false, err
	}
	if handoff != nil && *handoff != head {
		return true, nil
	}
	return tx.WriterReworkOutstanding(executionID)
}

func (a *App) revokeReadiness(tx storage.Tx, itemID string, row storage.Execution, state State) error {
	if state.Stage != Delivery || state.ReadyRevision == nil || Terminal(state.Status) {
		return nil
	}
	_, err := a.apply(tx, itemID, row, state, ReadyRevoked, map[string]string{"head": state.ReadyRevision.Head},
		DecisionOptions{}, nil, nil)
	return err
}

func (a *App) RecordLocalChecks(ctx context.Context, itemID, executionID string, request contract.LocalChecks) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := executionRow(tx, itemID, executionID)
		if err != nil {
			return err
		}
		state, err := readState(row.State)
		if err != nil {
			return err
		}
		if state.FinalOutput != nil {
			return &Conflict{"Execution is closed"}
		}
		observed, err := tx.HasObservedHead(executionID, request.Head)
		if err != nil {
			return err
		}
		if !observed {
			return &Conflict{"Observe the PR head before reporting its local checks"}
		}
		failures, err := contract.Canonical(request.Failures)
		if err != nil {
			return err
		}
		recorded, err := tx.RecordLocalChecks(executionID, request.Head, row.Version, timestamp(a.Clock()), failures)
		if err != nil {
			return err
		}
		result = map[string]any{"recorded": recorded}
		return nil
	})
	return result, err
}

func (a *App) ReconcilerHeartbeat(ctx context.Context, runnerID string, request *contract.ReconcilerHeartbeat) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		observedAt := a.Clock().UTC()
		now := timestamp(observedAt)
		if err := tx.ReconcilerHeartbeat(runnerID, now); err != nil {
			return err
		}
		if request != nil {
			for _, repositoryID := range request.DeploymentOrder {
				name := request.DeploymentChecks[repositoryID]
				rows, err := tx.DeploymentRetirements(repositoryID, name)
				if err != nil {
					return err
				}
				for _, row := range rows {
					var body observationPayload
					if err := json.Unmarshal([]byte(row.Payload), &body); err != nil {
						return err
					}
					if body.PR == nil || body.PR.ObservedPull == nil {
						return errors.New("Stored deployment observation has no PR")
					}
					if body.Deployment == nil {
						return errors.New("Stored deployment is not an object")
					}
					body.Deployment.State = "disabled"
					observation := contract.Observation{ObservedAt: contract.Timestamp{Time: observedAt.Truncate(time.Microsecond)},
						PR: body.PR.ObservedPull, Checks: body.Checks, CheckReasons: body.CheckReasons, Feedback: body.Feedback,
						MergedBranch: body.MergedBranch, TargetBase: body.TargetBase, Deployment: body.Deployment,
						DuplicateCount: body.DuplicateCount}
					if _, err := a.recordObservation(tx, row.ItemID, row.ExecutionID, observation); err != nil {
						return err
					}
				}
			}
		}
		result = map[string]any{"runner_id": runnerID, "last_seen": now}
		return nil
	})
	return result, err
}

func (a *App) RetireReconciler(ctx context.Context, runnerID string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		retired, err := tx.RetireReconciler(runnerID)
		if err != nil {
			return err
		}
		result = map[string]any{"runner_id": runnerID, "retired": retired}
		return nil
	})
	return result, err
}
