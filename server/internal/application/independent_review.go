package application

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func requireIndependentReview(tx storage.Tx, row storage.Execution, stamp string, details map[string]any) error {
	required, err := tx.IndependentReviewRequired(row.ID)
	if err != nil || required {
		return err
	}
	encoded, err := contract.Canonical(details)
	if err != nil {
		return err
	}
	return tx.AppendAuditEvent(row, "independent_review_required", encoded, stamp)
}

func reviewContext(tx storage.Tx, writerID string, request contract.ReviewHead) (storage.WriterRecord, storage.Execution, State, error) {
	writer, err := writerRecord(tx, writerID)
	if err != nil {
		return writer, storage.Execution{}, State{}, err
	}
	row, state, err := checkCurrent(tx, writer.ItemID, writer.ExecutionID, request.ExpectedVersion)
	if err != nil {
		return writer, row, state, err
	}
	if writer.EndedAt != nil || Terminal(state.Status) || state.Stopping != nil || state.PendingOutput != nil ||
		state.Stage != Delivery || !present(state.PrimaryPR) || !strings.EqualFold(*state.PrimaryPR, request.PRURL) {
		return writer, row, state, &Conflict{"Independent review requires a live delivery binding for the registered primary PR"}
	}
	return writer, row, state, nil
}

func matchDeliveryHead(tx storage.Tx, id string, candidate *string, head string) error {
	handoff, err := tx.Handoff(id)
	if err != nil {
		return err
	}
	if present(handoff) {
		candidate = handoff
	}
	if !sameText(candidate, &head) {
		return &Conflict{"PR head does not match the recorded candidate or publication handoff"}
	}
	return nil
}

func (a *App) WriterReview(ctx context.Context, writerID string, request contract.WriterReview) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, row, state, err := reviewContext(tx, writerID, request.ReviewHead)
		if err != nil {
			return err
		}
		isWriter, err := tx.WriterIdentityExists(row.ID, request.ReviewerID)
		if err != nil {
			return err
		}
		if !request.Independent || isWriter {
			return &Conflict{"A current or former writer on this execution is not an independent reviewer"}
		}
		if err := matchDeliveryHead(tx, row.ID, state.Candidate, request.Head); err != nil {
			return err
		}
		request.PRURL = *state.PrimaryPR
		receipt, err := tx.IndependentReviewReceipt(row.ID, request.PRURL, request.Head,
			request.ReviewerType, request.ReviewerID, request.Source)
		if err != nil {
			return err
		}
		if receipt != nil {
			if receipt.Verdict != request.Verdict || receipt.Scope != request.Scope {
				return &Conflict{"This review source is already recorded with different evidence"}
			}
			request.ExpectedVersion = json.Number(strconv.FormatInt(receipt.Version-1, 10))
			result = map[string]any{"recorded": true, "version": receipt.Version, "review": request, "recorded_at": receipt.RecordedAt}
			return nil
		}
		details, err := contract.Canonical(map[string]any{
			"writer_id": writer.ID, "pr_url": request.PRURL, "head": request.Head, "reviewer_type": request.ReviewerType,
			"reviewer_id": request.ReviewerID, "independent": request.Independent, "verdict": request.Verdict,
			"scope": request.Scope, "source": request.Source,
		})
		if err != nil {
			return err
		}
		now := timestamp(a.Clock())
		if err := tx.AppendAuditEvent(row, "independent_review", details, now); err != nil {
			return err
		}
		result = map[string]any{"recorded": true, "version": row.Version + 1, "review": request, "recorded_at": now}
		return nil
	})
	return result, err
}

// preMergeGate returns a *Conflict unless this writer's delivery may merge exactly this head now.
func preMergeGate(tx storage.Tx, writer storage.WriterRecord, row storage.Execution, state State, head string, auto bool) error {
	if state.Target != MergedTarget || state.PublicationMode != ReadyMode || state.Status != WaitingForExternal ||
		state.ExternalHold != nil || writer.Building || writer.BuildingRequestedAt != nil {
		return &Conflict{"Only a checked_in, ready delivery without a hold or outstanding rework can proceed to merge"}
	}
	if err := matchDeliveryHead(tx, row.ID, state.Candidate, head); err != nil {
		return err
	}
	required, err := tx.IndependentReviewRequired(row.ID)
	if err != nil || !required {
		return err
	}
	if auto {
		return &Conflict{"Independent review requires a direct merge pinned to its approved head, not auto-merge"}
	}
	approved, err := tx.IndependentReviewApproved(row.ID, *state.PrimaryPR, head, nil)
	if err == nil && !approved {
		err = &Conflict{"No recorded independent APPROVE verdict for exact head " + head}
	}
	return err
}

func (a *App) WriterPreMerge(ctx context.Context, writerID string, request contract.WriterPreMerge) (any, error) {
	var refusal error
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, row, state, err := reviewContext(tx, writerID, request.ReviewHead)
		if err != nil {
			return err
		}
		if request.RequireReview {
			if err := requireIndependentReview(tx, row, timestamp(a.Clock()), map[string]any{
				"writer_id": writer.ID, "reason": "Writer reported applicable independent review policy",
			}); err != nil {
				return err
			}
		}
		// A refusal still commits the review requirement recorded above.
		err = preMergeGate(tx, writer, row, state, request.Head, request.Auto)
		if _, ok := err.(*Conflict); ok {
			refusal = err
			return nil
		}
		return err
	})
	if err != nil {
		return nil, err
	}
	if refusal != nil {
		return nil, refusal
	}
	return map[string]any{"passed": true, "pr_url": request.PRURL, "head": request.Head}, nil
}

const (
	independentReviewGateViolation  = "independent_review_gate_violation"
	independentReviewOrderUncertain = "independent_review_order_uncertain"
)

func preMergeApproval(tx storage.Tx, executionID, url, head string, mergedAt time.Time) (approved, uncertain bool, err error) {
	cutoff := timestamp(mergedAt)
	approved, err = tx.IndependentReviewApproved(executionID, url, head, &cutoff)
	// GitHub normally reports merged_at at second precision. A verdict
	// within that second can change the outcome, but cannot prove order.
	if err == nil && mergedAt.Nanosecond() == 0 {
		uncertain, err = tx.IndependentReviewChanged(executionID, url, head, cutoff,
			timestamp(mergedAt.Add(time.Second)), approved)
	}
	return
}

func flagUnreviewedMerge(tx storage.Tx, itemID, executionID, url string, pull *contract.ObservedPull, stamp string, covered bool) error {
	required, err := tx.IndependentReviewRequired(executionID)
	if err != nil || !required {
		return err
	}
	kind := independentReviewGateViolation
	reason := url + " merged head " + pull.HeadSHA + " without a recorded independent APPROVE verdict verifiably preceding the merge"
	if pull.MergedAt != nil {
		approved, uncertain, err := preMergeApproval(tx, executionID, url, pull.HeadSHA, pull.MergedAt.Time)
		if err != nil {
			return err
		}
		if uncertain {
			kind = independentReviewOrderUncertain
			reason = url + " merged head " + pull.HeadSHA + " in the same reported second as a verdict that changed its approval status"
		} else if approved {
			return nil
		}
	}
	if covered && kind == independentReviewGateViolation {
		return nil
	}
	return raiseMergeFlag(tx, storage.FlagRecord{
		Kind: kind, ItemID: itemID, ExecutionID: executionID,
		Reason:    reason,
		Recovery:  "The Captain verifies who authorized the merge and reviews the exact merged head; a later review does not satisfy the pre-merge gate",
		FirstSeen: stamp, UpdatedAt: stamp,
	})
}
