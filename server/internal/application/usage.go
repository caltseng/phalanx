package application

import (
	"context"
	"encoding/json"
	"errors"
	"math/big"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type UsageBackfillView struct {
	WriterID       string          `json:"writer_id"`
	ItemID         string          `json:"item_id"`
	ExecutionID    string          `json:"execution_id"`
	SessionID      string          `json:"session_id"`
	Runtime        string          `json:"runtime"`
	CreatedAt      string          `json:"created_at"`
	EndedAt        string          `json:"ended_at"`
	UsageSeries    json.RawMessage `json:"usage_series"`
	ArchiveOutcome *string         `json:"archive_outcome"`
}

type priorUsageCredits struct {
	Quantity *contract.Quantity `json:"quantity"`
	Through  contract.Timestamp `json:"through"`
}

type storedUsageSnapshot struct {
	contract.UsageSnapshot
	PriorCredits   *priorUsageCredits   `json:"prior_credits,omitempty"`
	Reconciliation *usageReconciliation `json:"reconciliation,omitempty"`
}

type usageReconciliation struct {
	CaptainID  string                  `json:"captain_id"`
	RecordedAt string                  `json:"recorded_at"`
	Sequence   json.Number             `json:"sequence"`
	Superseded *contract.UsageSnapshot `json:"superseded"`
}

func storedUsageJSON(raw *string) (*storedUsageSnapshot, error) {
	if !present(raw) {
		return nil, nil
	}
	var snapshot *storedUsageSnapshot
	err := json.Unmarshal([]byte(*raw), &snapshot)
	return snapshot, err
}

func usageBackfillFilter() storage.UsageBackfillFilter {
	return storage.UsageBackfillFilter{
		// Preserve proactive collection for existing runtimes that may not submit a snapshot.
		Runtimes: []string{copilotAppRuntime, claudeCodeRuntime, codexRuntime}, PendingStatus: "pending_final", Limit: 100,
	}
}

func usageBackfillViews(rows []storage.UsageBackfillRow) []UsageBackfillView {
	views := make([]UsageBackfillView, 0, len(rows))
	for _, row := range rows {
		view := UsageBackfillView{
			WriterID: row.WriterID, ItemID: row.ItemID, ExecutionID: row.ExecutionID,
			SessionID: row.SessionID, Runtime: row.Runtime, CreatedAt: row.CreatedAt, EndedAt: row.EndedAt, ArchiveOutcome: row.ArchiveOutcome,
		}
		if row.Observation != nil {
			view.UsageSeries = json.RawMessage(*row.Observation)
		}
		views = append(views, view)
	}
	return views
}

func usageJSON(raw *string) (*contract.UsageSnapshot, error) {
	if !present(raw) {
		return nil, nil
	}
	var snapshot *contract.UsageSnapshot
	err := json.Unmarshal([]byte(*raw), &snapshot)
	return snapshot, err
}

func sameUsageSeries(first, second contract.UsageSnapshot) bool {
	return first.Runtime == second.Runtime && first.Provider == second.Provider && first.Account == second.Account &&
		first.Origin == second.Origin && first.SessionID == second.SessionID && first.Source == second.Source &&
		first.Epoch == second.Epoch && (first.Model == nil && second.Model == nil || sameText(first.Model, second.Model)) &&
		first.Scope == second.Scope &&
		first.WindowStart.Truncate(time.Microsecond).Format(time.RFC3339Nano) ==
			second.WindowStart.Truncate(time.Microsecond).Format(time.RFC3339Nano)
}

func nativeCopilotUsage(snapshot contract.UsageSnapshot) bool {
	return snapshot.Runtime == copilotAppRuntime && snapshot.Provider == "github-copilot" &&
		snapshot.Epoch == "session-created" && snapshot.Origin == "app-local-history" &&
		snapshot.Source == "app_session_metadata" && snapshot.Scope == "item_exclusive"
}

func usageCountersDecreased(previous, current contract.UsageSnapshot) (bool, error) {
	next := current.Tokens.Fields()
	for name, old := range previous.Tokens.Fields() {
		wasComplete := old != nil
		before, beforeKnown := previous.TokenCoverage[name]
		after, afterKnown := current.TokenCoverage[name]
		if beforeKnown && afterKnown && (after.Events < before.Events || after.Measured < before.Measured) {
			return true, nil
		}
		if old == nil {
			old = before.Subtotal
		}
		if old == nil {
			continue
		}
		value := next[name]
		// Reasoning is an optional part of output; one message without it must not block newer totals.
		if value == nil && name == "reasoning" && current.Runtime == claudeCodeRuntime {
			continue
		}
		if value == nil && nativeCopilotUsage(current) && name != "input" && name != "output" &&
			(!wasComplete || current.Cutoff.After(previous.Cutoff.Time)) {
			value = after.Subtotal
		}
		if value == nil {
			return true, nil
		}
		first, err := old.Int64()
		if err != nil {
			return false, err
		}
		second, err := value.Int64()
		if err != nil {
			return false, err
		}
		if second < first {
			return true, nil
		}
	}
	return false, nil
}

func usageQuantityDecreased(previous, current *contract.Quantity) (bool, error) {
	if previous == nil {
		return false, nil
	}
	if current == nil || previous.Unit != current.Unit || previous.Basis != current.Basis || previous.Source != current.Source {
		return true, nil
	}
	first, firstOK := new(big.Rat).SetString(previous.Amount)
	second, secondOK := new(big.Rat).SetString(current.Amount)
	if !firstOK || !secondOK {
		return false, errors.New("Stored usage quantity amount is not decimal")
	}
	return second.Cmp(first) < 0, nil
}

func (a *App) observeUsage(tx storage.Tx, writer storage.WriterRecord, snapshot contract.UsageSnapshot, reconcileCaptain string) (any, error) {
	if !present(writer.ConfirmedAt) || writer.Runtime != snapshot.Runtime ||
		writer.SessionID == nil || *writer.SessionID != snapshot.SessionID {
		return nil, &Conflict{"Usage requires this writer's confirmed runtime and native session"}
	}
	if snapshot.Scope == "item_exclusive" {
		created, err := time.Parse(time.RFC3339Nano, writer.CreatedAt)
		if err != nil {
			return nil, err
		}
		if snapshot.WindowStart.Before(created) {
			return nil, &Conflict{"Item-exclusive window cannot predate writer allocation"}
		}
	}
	var ended time.Time
	if present(writer.EndedAt) {
		var err error
		ended, err = time.Parse(time.RFC3339Nano, *writer.EndedAt)
		if err != nil {
			return nil, err
		}
		if snapshot.Cutoff.After(ended) {
			return nil, &Conflict{"Late observation must retain a cutoff within ended writer ownership"}
		}
	}
	raw, err := contract.Canonical(snapshot)
	if err != nil {
		return nil, err
	}
	existing, err := tx.UsageRecord(writer.ID)
	if err != nil {
		return nil, err
	}
	var previous *storedUsageSnapshot
	var failure *contract.UsageSnapshot
	var reconciliation *usageReconciliation
	sequence, err := snapshot.Sequence.Int64()
	if err != nil {
		return nil, err
	}
	if existing != nil {
		previous, err = storedUsageJSON(existing.SnapshotJSON)
		if err != nil {
			return nil, err
		}
		failure, err = usageJSON(existing.FailureJSON)
		if err != nil {
			return nil, err
		}
		latest := failure
		if previous != nil {
			reconciliation = previous.Reconciliation
		}
		if latest == nil && previous != nil {
			latest = &previous.UsageSnapshot
		}
		if latest != nil {
			if sequence <= existing.Sequence {
				first, err := contract.Canonical(snapshot)
				if err != nil {
					return nil, err
				}
				second, err := contract.Canonical(latest)
				if err != nil {
					return nil, err
				}
				if first == second && (reconcileCaptain == "" || reconciliation != nil && reconciliation.Sequence == snapshot.Sequence) {
					return map[string]any{"accepted": false, "reason": "Identical cumulative snapshot already observed"}, nil
				}
				return nil, &Conflict{"Stale or conflicting usage sequence; read the latest observation"}
			}
			observed, err := time.Parse(time.RFC3339Nano, existing.ObservedAt)
			if err != nil {
				return nil, err
			}
			if snapshot.ObservedAt.Before(observed) {
				return nil, &Conflict{"Out-of-order usage observation"}
			}
			if !sameUsageSeries(snapshot, *latest) {
				return nil, &Conflict{"Usage series changed; preserve its original attribution and epoch"}
			}
		}
	}
	finalFailure := failure != nil && !ended.IsZero() && failure.Cutoff.Equal(ended)
	if reconcileCaptain != "" {
		credits := snapshot.Credits
		if reconciliation != nil || !finalFailure || !nativeCopilotUsage(snapshot) ||
			snapshot.Status != "observed" || credits == nil ||
			credits.Unit != "GitHub AI credits" || credits.Basis != "provider_reported" ||
			credits.Source != "Copilot assistant_usage_events.total_nano_aiu" ||
			snapshot.Tokens.Input == nil || snapshot.Tokens.Output == nil ||
			snapshot.TokenCoverage["input"].Events == 0 || snapshot.TokenCoverage["output"].Events == 0 {
			return nil, &Conflict{"Reconciliation requires an unreconciled final unavailable record and a complete native credit and input/output measurement"}
		}
		if !snapshot.Cutoff.Equal(ended) || !snapshot.WindowStart.Equal(failure.WindowStart.Time) {
			return nil, &Conflict{"Reconciliation must use the recorded window start and exact ownership cutoff"}
		}
		reconciliation = &usageReconciliation{CaptainID: reconcileCaptain, RecordedAt: timestamp(a.Clock()),
			Sequence: snapshot.Sequence, Superseded: failure}
	} else if finalFailure && nativeCopilotUsage(snapshot) && snapshot.Status != "unavailable" {
		return nil, &Conflict{"Use explicit reconciliation to replace final unavailable native Copilot usage"}
	}
	var priorCredits *priorUsageCredits
	if previous != nil {
		if snapshot.Cutoff.Before(previous.Cutoff.Time) {
			return nil, &Conflict{"Usage cutoff moved backwards"}
		}
		if snapshot.Status != "unavailable" {
			decreased, err := usageCountersDecreased(previous.UsageSnapshot, snapshot)
			if err != nil {
				return nil, err
			}
			if decreased {
				return nil, &Conflict{"Cumulative counters decreased or disappeared; report a coverage gap"}
			}
			previousCredits := previous.Credits
			priorCredits = previous.PriorCredits
			if priorCredits != nil {
				previousCredits = priorCredits.Quantity
			}
			// A Copilot token window can grow while credit coverage becomes incomplete.
			// Keep the earlier credit measurement separate from the new window's totals.
			if writer.Runtime == copilotAppRuntime && snapshot.Credits == nil && previousCredits != nil &&
				(priorCredits != nil || snapshot.Cutoff.After(previous.Cutoff.Time)) {
				if priorCredits == nil {
					priorCredits = &priorUsageCredits{Quantity: previousCredits, Through: previous.Cutoff}
				}
				previousCredits = nil
			} else if snapshot.Credits != nil {
				priorCredits = nil
			}
			for _, pair := range [][2]*contract.Quantity{{previousCredits, snapshot.Credits}, {previous.Money, snapshot.Money}} {
				decreased, err := usageQuantityDecreased(pair[0], pair[1])
				if err != nil {
					return nil, err
				}
				if decreased {
					return nil, &Conflict{"Cumulative quantity changed units, basis or decreased"}
				}
			}
		}
	}
	var snapshotJSON, failureJSON *string
	if snapshot.Status == "unavailable" {
		failureJSON = &raw
		if previous != nil {
			snapshotJSON = existing.SnapshotJSON
		}
	} else {
		if priorCredits != nil || reconciliation != nil {
			raw, err = contract.Canonical(storedUsageSnapshot{UsageSnapshot: snapshot, PriorCredits: priorCredits,
				Reconciliation: reconciliation})
			if err != nil {
				return nil, err
			}
		}
		snapshotJSON = &raw
	}
	stamp, err := snapshot.ObservedAt.JSONValue()
	if err != nil {
		return nil, err
	}
	if err := tx.SaveUsage(writer.ID, sequence, stamp.(string), snapshotJSON, failureJSON); err != nil {
		return nil, err
	}
	return map[string]any{"accepted": true, "status": snapshot.Status}, nil
}

func (a *App) OwnUsage(ctx context.Context, writerID string, snapshot contract.UsageSnapshot) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		if present(writer.EndedAt) {
			return &Conflict{"The writer has ended"}
		}
		result, err = a.observeUsage(tx, writer, snapshot, "")
		return err
	})
	return result, err
}

func (a *App) CaptainUsage(ctx context.Context, itemID, executionID, writerID string, request contract.CaptainUsage) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := boundWriter(tx, itemID, executionID, writerID)
		if err != nil {
			return err
		}
		if _, err := requireActingCaptain(tx, request.CaptainID, "An ended Captain cannot act on writers"); err != nil {
			return err
		}
		captain, err := captainRow(tx, request.CaptainID)
		if err != nil {
			return err
		}
		scope, err := captainScope(captain)
		if err != nil {
			return err
		}
		item, err := tx.Item(itemID)
		if err != nil {
			return err
		}
		if _, allowed := scope[item.RepositoryID]; !allowed {
			return &Forbidden{"Usage observation is outside this Captain's repository scope"}
		}
		reconcileCaptain := ""
		if request.ReconcileUnavailable {
			row, err := executionRow(tx, itemID, executionID)
			if err != nil {
				return err
			}
			state, err := readState(row.State)
			if err != nil {
				return err
			}
			if !Terminal(state.Status) {
				return &Conflict{"Usage reconciliation requires a closed execution"}
			}
			rows, err := tx.UsageProjection(itemID)
			if err != nil {
				return err
			}
			unique := false
			for _, row := range rows {
				unique = unique || row.WriterID == writerID && row.Bindings == 1
			}
			if !unique {
				return &Conflict{"Usage reconciliation requires a uniquely bound native session"}
			}
			reconcileCaptain = request.CaptainID
		}
		result, err = a.observeUsage(tx, writer, request.Snapshot, reconcileCaptain)
		return err
	})
	return result, err
}
