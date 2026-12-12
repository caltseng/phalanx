package application

import (
	"context"
	"encoding/json"
	"errors"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type captainBriefingEnvelope struct {
	Revision           int64           `json:"revision"`
	BaseRevision       int64           `json:"base_revision"`
	AuthorityRevision  string          `json:"authority_revision"`
	SnapshotDigest     string          `json:"snapshot_digest"`
	FullReconciliation bool            `json:"full_reconciliation"`
	Payload            json.RawMessage `json:"payload"`
}

func briefingRow(tx storage.Tx, id string) (storage.CaptainBriefing, error) {
	row, err := tx.CaptainBriefing(id)
	if errors.Is(err, storage.ErrNotFound) {
		return storage.CaptainBriefing{CaptainID: id}, nil
	}
	return row, err
}

func briefingView(row storage.CaptainBriefing) (map[string]any, error) {
	result := map[string]any{
		"acknowledged_revision": row.AcknowledgedRevision,
		"issued_revision":       row.IssuedRevision,
		"pending":               nil,
	}
	if row.AcknowledgedRevision > 0 {
		if row.AcknowledgedAuthority == nil || row.AcknowledgedDigest == nil || row.AcknowledgedSnapshotJSON == nil {
			return nil, errors.New("Stored Captain briefing cursor is incomplete or invalid; full reconciliation required")
		}
		result["acknowledged_authority_revision"] = *row.AcknowledgedAuthority
		result["acknowledged_digest"] = *row.AcknowledgedDigest
		var snapshot json.RawMessage = []byte(*row.AcknowledgedSnapshotJSON)
		if !json.Valid(snapshot) || contract.Digest(string(snapshot)) != *row.AcknowledgedDigest {
			return nil, errors.New("Stored Captain briefing cursor is incomplete or invalid; full reconciliation required")
		}
		result["acknowledged_snapshot"] = snapshot
	} else if row.AcknowledgedAuthority != nil || row.AcknowledgedDigest != nil || row.AcknowledgedSnapshotJSON != nil {
		return nil, errors.New("Stored Captain briefing cursor is incomplete or invalid; full reconciliation required")
	}
	if row.PendingRevision != nil {
		if row.PendingAuthority == nil || row.PendingDigest == nil || row.PendingSnapshotJSON == nil ||
			row.PendingPayloadJSON == nil || contract.Digest(*row.PendingSnapshotJSON) != *row.PendingDigest ||
			!json.Valid([]byte(*row.PendingPayloadJSON)) {
			return nil, errors.New("Stored Captain briefing delivery is incomplete or invalid; full reconciliation required")
		}
		result["pending"] = json.RawMessage(*row.PendingPayloadJSON)
	} else if row.PendingAuthority != nil || row.PendingDigest != nil || row.PendingSnapshotJSON != nil ||
		row.PendingPayloadJSON != nil || row.PendingFull {
		return nil, errors.New("Stored Captain briefing delivery is incomplete or invalid; full reconciliation required")
	}
	return result, nil
}

func (a *App) CaptainBriefing(ctx context.Context, id string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if _, err := requireActingCaptain(tx, id, "An ended Captain cannot read briefings"); err != nil {
			return err
		}
		row, err := briefingRow(tx, id)
		if err != nil {
			return err
		}
		result, err = briefingView(row)
		return err
	})
	return result, err
}

func (a *App) PrepareCaptainBriefing(ctx context.Context, id string, request contract.CaptainBriefingRequest) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if _, err := requireActingCaptain(tx, id, "An ended Captain cannot prepare briefings"); err != nil {
			return err
		}
		expected, err := request.ExpectedRevision.Int64()
		if err != nil || expected > 9007199254740991 {
			return &BadRequest{"Invalid briefing cursor"}
		}
		digest := contract.Digest(request.SnapshotJSON)
		if request.SnapshotDigest != "" && digest != request.SnapshotDigest {
			return &BadRequest{"Briefing snapshot digest does not match its content"}
		}
		row, err := briefingRow(tx, id)
		if err != nil {
			return err
		}
		if expected != row.AcknowledgedRevision {
			return &Conflict{"Briefing cursor gap; read current briefing state and complete a full reconciliation"}
		}

		samePending := row.PendingRevision != nil && row.PendingAuthority != nil &&
			row.PendingDigest != nil && row.PendingSnapshotJSON != nil &&
			*row.PendingAuthority == request.AuthorityRevision && *row.PendingDigest == digest &&
			*row.PendingSnapshotJSON == request.SnapshotJSON
		// A canary may fall back to full reconciliation only if its observation changed.
		if samePending && (!request.FullReconciliation || row.PendingFull || request.ReconcilePending) {
			result = map[string]any{"status": "pending", "briefing": json.RawMessage(*row.PendingPayloadJSON),
				"replayed": true}
			return nil
		}
		if row.PendingRevision != nil && !request.FullReconciliation {
			return &Conflict{"A prior briefing is unacknowledged; complete a full reconciliation before advancing"}
		}
		if row.AcknowledgedRevision == 0 && !request.FullReconciliation {
			return &Conflict{"Initial briefing requires a full reconciliation"}
		}
		if row.AcknowledgedAuthority != nil && *row.AcknowledgedAuthority != request.AuthorityRevision &&
			!request.FullReconciliation {
			return &Conflict{"Authority revision changed; complete a full reconciliation"}
		}
		if row.PendingRevision == nil && row.AcknowledgedDigest != nil &&
			*row.AcknowledgedDigest == digest && row.AcknowledgedAuthority != nil &&
			*row.AcknowledgedAuthority == request.AuthorityRevision && !request.FullReconciliation {
			result = map[string]any{"status": "unchanged", "revision": row.AcknowledgedRevision,
				"authority_revision": request.AuthorityRevision, "snapshot_digest": digest}
			return nil
		}
		if row.IssuedRevision == 1<<63-1 {
			return &Conflict{"Briefing revision space exhausted; preserve the Captain and request operator recovery"}
		}
		revision := row.IssuedRevision + 1
		envelope, err := contract.Canonical(captainBriefingEnvelope{
			Revision: revision, BaseRevision: row.AcknowledgedRevision,
			AuthorityRevision: request.AuthorityRevision, SnapshotDigest: digest,
			FullReconciliation: request.FullReconciliation, Payload: json.RawMessage(request.PayloadJSON),
		})
		if err != nil {
			return err
		}
		authority := request.AuthorityRevision
		pendingRevision := revision
		pendingDigest := digest
		pendingSnapshot := request.SnapshotJSON
		pendingPayload := string(envelope)
		row.IssuedRevision = revision
		row.PendingRevision = &pendingRevision
		row.PendingAuthority = &authority
		row.PendingDigest = &pendingDigest
		row.PendingSnapshotJSON = &pendingSnapshot
		row.PendingPayloadJSON = &pendingPayload
		row.PendingFull = request.FullReconciliation
		row.UpdatedAt = timestamp(a.Clock())
		if err := tx.SaveCaptainBriefing(row); err != nil {
			return err
		}
		result = map[string]any{"status": "pending", "briefing": json.RawMessage(pendingPayload),
			"replayed": false}
		return nil
	})
	return result, err
}

func (a *App) AcknowledgeCaptainBriefing(ctx context.Context, id string, request contract.CaptainBriefingAck) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if _, err := requireActingCaptain(tx, id, "An ended Captain cannot acknowledge briefings"); err != nil {
			return err
		}
		revision, err := request.Revision.Int64()
		if err != nil || revision > 9007199254740991 {
			return &BadRequest{"Invalid briefing revision"}
		}
		row, err := briefingRow(tx, id)
		if err != nil {
			return err
		}
		if row.AcknowledgedRevision == revision && row.AcknowledgedDigest != nil &&
			*row.AcknowledgedDigest == request.SnapshotDigest {
			result, err = briefingView(row)
			return err
		}
		if row.PendingRevision == nil || *row.PendingRevision != revision ||
			row.PendingDigest == nil || *row.PendingDigest != request.SnapshotDigest {
			return &Conflict{"Briefing acknowledgement does not match the current pending delivery"}
		}
		row.AcknowledgedRevision = revision
		row.AcknowledgedAuthority = row.PendingAuthority
		row.AcknowledgedDigest = row.PendingDigest
		row.AcknowledgedSnapshotJSON = row.PendingSnapshotJSON
		row.PendingRevision = nil
		row.PendingAuthority = nil
		row.PendingDigest = nil
		row.PendingSnapshotJSON = nil
		row.PendingPayloadJSON = nil
		row.PendingFull = false
		row.UpdatedAt = timestamp(a.Clock())
		if err := tx.SaveCaptainBriefing(row); err != nil {
			return err
		}
		result, err = briefingView(row)
		return err
	})
	return result, err
}
