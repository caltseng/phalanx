package application

import (
	"context"
	"strings"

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
	return tx.AppendReviewEvent(row, "independent_review_required", encoded, stamp)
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
		if !request.Independent || request.ReviewerID == writer.ID || request.ReviewerID == writer.Nonce ||
			sameText(writer.SessionID, &request.ReviewerID) || sameText(writer.SessionURL, &request.ReviewerID) {
			return &Conflict{"A writer's own review is not an independent verdict"}
		}
		if err := matchDeliveryHead(tx, row.ID, state.Candidate, request.Head); err != nil {
			return err
		}
		request.PRURL = *state.PrimaryPR
		details, err := contract.Canonical(map[string]any{
			"writer_id": writer.ID, "pr_url": request.PRURL, "head": request.Head, "reviewer_type": request.ReviewerType,
			"reviewer_id": request.ReviewerID, "independent": request.Independent, "verdict": request.Verdict,
			"scope": request.Scope, "source": request.Source,
		})
		if err != nil {
			return err
		}
		now := timestamp(a.Clock())
		if err := tx.AppendReviewEvent(row, "independent_review", details, now); err != nil {
			return err
		}
		result = map[string]any{"recorded": true, "version": row.Version + 1, "review": request, "recorded_at": now}
		return nil
	})
	return result, err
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
		if state.Target != MergedTarget || state.PublicationMode != ReadyMode || state.Status != WaitingForExternal ||
			state.ExternalHold != nil || writer.Building || writer.BuildingRequestedAt != nil {
			refusal = &Conflict{"Only a checked_in, ready delivery without a hold or outstanding rework can proceed to merge"}
			return nil
		}
		if err := matchDeliveryHead(tx, row.ID, state.Candidate, request.Head); err != nil {
			if _, ok := err.(*Conflict); ok {
				refusal = err
				return nil
			}
			return err
		}
		required, err := tx.IndependentReviewRequired(row.ID)
		if err != nil || !required {
			return err
		}
		if request.Auto {
			refusal = &Conflict{"Independent review requires a direct merge pinned to its approved head, not auto-merge"}
			return nil
		}
		approved, err := tx.IndependentReviewApproved(row.ID, *state.PrimaryPR, request.Head, nil)
		if err != nil {
			return err
		}
		if !approved {
			refusal = &Conflict{"No recorded independent APPROVE verdict for exact head " + request.Head}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	if refusal != nil {
		return nil, refusal
	}
	return map[string]any{"passed": true, "pr_url": request.PRURL, "head": request.Head}, nil
}

func flagUnreviewedMerge(tx storage.Tx, itemID, executionID, url string, pull *contract.ObservedPull, stamp string) error {
	required, err := tx.IndependentReviewRequired(executionID)
	if err != nil || !required {
		return err
	}
	if pull.MergedAt != nil {
		cutoff := timestamp(pull.MergedAt.Time)
		approved, err := tx.IndependentReviewApproved(executionID, url, pull.HeadSHA, &cutoff)
		if err != nil || approved {
			return err
		}
	}
	_, err = tx.RaiseFlag(storage.FlagRecord{
		Kind: "independent_review_gate_violation", ItemID: itemID, ExecutionID: executionID,
		Reason:    url + " merged head " + pull.HeadSHA + " without a recorded independent APPROVE verdict verifiably preceding the merge",
		Recovery:  "The Captain verifies who authorized the merge and reviews the exact merged head; a later review does not satisfy the pre-merge gate",
		FirstSeen: stamp, UpdatedAt: stamp,
	})
	return err
}
