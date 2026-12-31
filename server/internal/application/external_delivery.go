package application

import (
	"context"
	"encoding/json"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

// RecordExternalDelivery completes a checked_in execution from caller-verified GitHub evidence
// that its work merged outside a Phalanx writer, or repairs a cancellation of such work.
func (a *App) RecordExternalDelivery(ctx context.Context, itemID, executionID string, request contract.ExternalDelivery,
	actor string, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "external-delivery:"+itemID+":"+executionID, key, request, func() (any, error) {
			if request.CaptainID != nil {
				if _, err := requireActingCaptain(tx, *request.CaptainID, "An ended Captain cannot record external delivery"); err != nil {
					return nil, err
				}
			}
			row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
			if err != nil {
				return nil, err
			}
			if request.Repair != (state.Status == Cancelled) {
				if request.Repair {
					return nil, &Conflict{"Repair applies only to a cancelled execution"}
				}
				return nil, &Conflict{"A cancelled execution records external delivery only as an explicit repair"}
			}
			url, targetBranch, err := itemPullURL(tx, itemID, string(request.PR.Number))
			if err != nil {
				return nil, err
			}
			target := request.TargetBase
			if present(targetBranch) {
				target = *targetBranch
			}
			pull := request.PR
			if pull.BaseRef != target {
				return nil, &Conflict{url + " merged into " + pull.BaseRef + ", not the item's target branch " + target}
			}
			outstanding, err := tx.HasOutstandingWork(executionID)
			if err != nil {
				return nil, err
			}
			if outstanding || state.Status == Running {
				return nil, &Conflict{"External delivery cannot complete work with an active writer or open attempt; withdraw it first"}
			}
			mergedAt, err := observedMergedAt(pull)
			if err != nil {
				return nil, err
			}
			pr := &PullRequest{URL: url, Revision: Revision{pull.HeadSHA, pull.BaseSHA}, MergeCommit: pull.MergeCommit,
				Closed: true, MergeMethod: pull.MergeMethod, MergedAt: mergedAt}
			details := map[string]any{"actor": actor, "reason": request.Reason, "pr": url, "head": pull.HeadSHA,
				"base": pull.BaseRef, "merge_commit": *pull.MergeCommit, "merged_at": *mergedAt,
				"previous_status": state.Status, "repair": request.Repair}
			if request.CaptainID != nil {
				details["captain_id"] = *request.CaptainID
			}
			if state.Candidate != nil && *state.Candidate != pull.HeadSHA {
				details["head_drift"] = "Merged head differs from the recorded candidate " + *state.Candidate
			}
			if err := flagUnreviewedMerge(tx, itemID, executionID, url, pull, timestamp(a.Clock()), false); err != nil {
				return nil, err
			}
			return a.apply(tx, itemID, row, state, ExternalDelivery, details,
				DecisionOptions{Evidence: Evidence{PR: pr}}, nil, nil)
		})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}

// itemPullURL names a PR in the item's registered GitHub repository and returns the item's
// own target branch, if it set one.
func itemPullURL(tx storage.Tx, itemID, number string) (string, *string, error) {
	item, err := tx.Item(itemID)
	if err == storage.ErrNotFound {
		return "", nil, &Missing{"Work item not found"}
	}
	if err != nil {
		return "", nil, err
	}
	var body struct {
		TargetBranch *string `json:"target_branch"`
	}
	if err := json.Unmarshal([]byte(item.Request), &body); err != nil {
		return "", nil, err
	}
	repository, err := tx.Repository(item.RepositoryID)
	if err != nil {
		return "", nil, err
	}
	name := githubRepository(repository.Remote)
	if name == nil {
		return "", nil, &Conflict{"GitHub evidence requires a registered github.com remote"}
	}
	return "https://github.com/" + *name + "/pull/" + number, body.TargetBranch, nil
}

func observedMergedAt(pull *contract.ObservedPull) (*string, error) {
	if pull.MergedAt == nil {
		return nil, nil
	}
	raw, err := pull.MergedAt.MarshalJSON()
	if err != nil {
		return nil, err
	}
	var text string
	if err := json.Unmarshal(raw, &text); err != nil {
		return nil, err
	}
	if strings.HasSuffix(text, "Z") {
		text = strings.TrimSuffix(text, "Z") + "+00:00"
	}
	return &text, nil
}
