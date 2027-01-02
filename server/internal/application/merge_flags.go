package application

import (
	"context"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const reviewMergeRecovery = "; then record the outcome with `phx shift review-flag`, or `phalanx review-flag` as the owner"

// reviewableMergeFlag names flags about a merge that already happened. Nothing can undo the
// condition, so only a recorded review outcome closes them.
func reviewableMergeFlag(kind string) bool {
	switch kind {
	case mergeOutsideCheckInTarget, independentReviewGateViolation, independentReviewOrderUncertain, mergeAfterExecutionStopped:
		return true
	}
	return false
}

// raiseMergeFlag keeps a reviewed merge closed when the same merge is observed again.
func raiseMergeFlag(tx storage.Tx, flag storage.FlagRecord) error {
	reviewed, err := tx.MergeFlagReviewed(flag.ExecutionID, flag.Kind)
	if err != nil || reviewed {
		return err
	}
	_, err = tx.RaiseFlag(flag)
	return err
}

// ReviewMergeFlag records what a Captain or the owner concluded about a past merge, then removes the
// open flag. The execution history keeps the flag's evidence with the outcome.
func (a *App) ReviewMergeFlag(ctx context.Context, itemID, executionID string, request contract.FlagReview,
	actor string, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "flag-review:"+itemID+":"+executionID, key, request, func() (any, error) {
			if !reviewableMergeFlag(request.Kind) {
				return nil, &Conflict{"Only flags about a past merge take a review outcome; " + request.Kind + " clears when its condition does"}
			}
			reviewer := "owner"
			if request.CaptainID != nil {
				if _, err := requireActingCaptain(tx, *request.CaptainID, "An ended Captain cannot review a flag"); err != nil {
					return nil, err
				}
				reviewer = "Captain " + *request.CaptainID
			}
			row, err := executionRow(tx, itemID, executionID)
			if err != nil {
				return nil, err
			}
			flags, err := tx.StoredFlags(executionID)
			if err != nil {
				return nil, err
			}
			for _, flag := range flags {
				if flag.Kind != request.Kind || flag.ItemID != itemID {
					continue
				}
				details := map[string]any{"kind": flag.Kind, "outcome": request.Outcome, "actor": actor,
					"captain_id": request.CaptainID, "flag_reason": flag.Reason, "first_seen": flag.FirstSeen,
					"reason": flag.Kind + " reviewed by " + reviewer + ": " + request.Outcome}
				encoded, err := contract.Canonical(details)
				if err != nil {
					return nil, err
				}
				now := timestamp(a.Clock())
				if err := tx.AppendAuditEvent(row, "merge_flag_reviewed", encoded, now); err != nil {
					return nil, err
				}
				if _, err := tx.ClearFlag(flag.Kind, flag.ItemID, flag.ExecutionID, flag.CaptainID); err != nil {
					return nil, err
				}
				return map[string]any{"item_id": itemID, "execution_id": executionID, "kind": flag.Kind,
					"outcome": request.Outcome, "captain_id": request.CaptainID, "recorded_at": now}, nil
			}
			return nil, &Missing{"No open " + request.Kind + " flag on this execution"}
		})
		return err
	})
	return result, err
}
