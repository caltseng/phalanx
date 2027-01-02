package application

import (
	"encoding/json"
	"errors"
	"math/big"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type usageSession struct {
	WriterID         string                  `json:"writer_id"`
	ExecutionID      string                  `json:"execution_id"`
	Runtime          string                  `json:"runtime"`
	SessionID        *string                 `json:"session_id"`
	CreatedAt        string                  `json:"created_at"`
	EndedAt          *string                 `json:"ended_at"`
	UniqueBinding    bool                    `json:"unique_binding"`
	Included         bool                    `json:"included"`
	Status           string                  `json:"status"`
	Reason           string                  `json:"reason"`
	Snapshot         *contract.UsageSnapshot `json:"snapshot"`
	Estimate         *usageEstimate          `json:"estimate,omitempty"`
	PriorCredits     *priorUsageCredits      `json:"prior_credits,omitempty"`
	Reconciliation   *usageReconciliation    `json:"reconciliation,omitempty"`
	AcquisitionError *contract.UsageSnapshot `json:"acquisition_error"`
	Final            bool                    `json:"final"`
}

func projectedUsage(row storage.UsageProjectionRow) (usageSession, error) {
	stored, err := storedUsageJSON(row.SnapshotJSON)
	if err != nil {
		return usageSession{}, err
	}
	failure, err := usageJSON(row.FailureJSON)
	if err != nil {
		return usageSession{}, err
	}
	result := usageSession{WriterID: row.WriterID, ExecutionID: row.ExecutionID, Runtime: row.Runtime,
		SessionID: row.SessionID, CreatedAt: row.CreatedAt, EndedAt: row.EndedAt,
		UniqueBinding: row.Bindings == 1, Status: "unavailable",
		Reason:           "No authorized native usage observation; retry at an ordinary runtime observation",
		AcquisitionError: failure}
	var snapshot *contract.UsageSnapshot
	if stored != nil {
		snapshot = &stored.UsageSnapshot
		result.Snapshot, result.PriorCredits = snapshot, stored.PriorCredits
		result.Reconciliation = stored.Reconciliation
		if result.Estimate, err = estimateUsage(*snapshot); err != nil {
			return result, err
		}
		result.Included = snapshot.Scope == "item_exclusive" && row.Bindings == 1
		result.Status, result.Reason = snapshot.Status, snapshot.Reason
	} else if failure != nil {
		result.Reason = failure.Reason
	}
	if snapshot != nil {
		if present(row.EndedAt) {
			ended, err := time.Parse(time.RFC3339Nano, *row.EndedAt)
			if err != nil {
				return result, err
			}
			result.Final = failure == nil && snapshot.Status != "pending_final" && !snapshot.Cutoff.Before(ended)
		}
		if result.Status == "observed" && !result.Final && failure == nil {
			result.Status = "pending_final"
			result.Reason += "; final ownership boundary not observed"
		}
	}
	if snapshot != nil && (failure != nil || !result.Included) {
		result.Status, result.Reason = "partial", "Session lifetime or reused native session; excluded from attributable subtotal"
		if failure != nil {
			result.Reason = failure.Reason
		}
	}
	return result, nil
}

func usageSubtotal(sessions []usageSession) (map[string]any, error) {
	fields, covered, statuses := map[string][]json.Number{}, map[string]int{}, map[string]bool{}
	incomplete := map[string]int{}
	included := 0
	final := true
	creditCount := 0
	var credit *contract.Quantity
	var provider string
	var creditTotal big.Rat
	compatibleCredits := true
	for _, row := range sessions {
		statuses[row.Status] = true
		if !row.Included {
			continue
		}
		if row.Snapshot == nil {
			return nil, errors.New("Included usage snapshot is not an object")
		}
		included++
		final = final && row.Final
		if quantity := row.Snapshot.Credits; quantity != nil {
			amount, ok := new(big.Rat).SetString(quantity.Amount)
			if !ok {
				return nil, errors.New("Stored usage quantity amount is not decimal")
			}
			if credit == nil {
				copy := *quantity
				credit, provider = &copy, row.Snapshot.Provider
			} else if provider != row.Snapshot.Provider || credit.Unit != quantity.Unit {
				compatibleCredits = false
			} else {
				if quantity.Basis == "estimated" {
					credit.Basis = "estimated"
				}
				if credit.Source != quantity.Source {
					credit.Source = "Multiple provider observations"
				}
			}
			creditCount++
			creditTotal.Add(&creditTotal, amount)
		}
		for name, value := range row.Snapshot.Tokens.Fields() {
			if value != nil {
				fields[name] = append(fields[name], *value)
			}
		}
		for name, coverage := range row.Snapshot.TokenCoverage {
			if coverage.Measured < coverage.Events {
				incomplete[name]++
			}
		}
	}
	tokens := map[string]any{}
	for _, name := range contract.TokenFields {
		total, err := contract.SumUsageCounters(fields[name])
		if err != nil {
			return nil, err
		}
		tokens[name], covered[name] = total, len(fields[name])
	}
	status := "partial"
	if included == 0 {
		status = "unavailable"
	} else if len(statuses) == 1 && statuses["pending_final"] {
		status = "pending_final"
	} else if len(statuses) == 1 && statuses["observed"] && included == len(sessions) {
		status = "observed"
	}
	result := map[string]any{"tokens": tokens, "field_sessions": covered, "covered_sessions": included,
		"bound_sessions": len(sessions), "status": status}
	estimate, err := sumUsageEstimates(sessions)
	if err != nil {
		return nil, err
	}
	if estimate != nil {
		result["estimate"] = estimate
	}
	if len(incomplete) != 0 {
		result["incomplete_token_sessions"] = incomplete
	}
	if credit != nil && compatibleCredits && creditCount == included {
		if creditCount > 1 {
			credit.Amount = strings.TrimRight(strings.TrimRight(creditTotal.FloatString(9), "0"), ".")
		}
		result["credits"] = credit
		result["credits_status"] = "provisional"
		if final {
			result["credits_status"] = "final"
		}
	}
	return result, nil
}

func usageProjection(tx storage.Tx, itemID, executionID string) (map[string]any, error) {
	rows, err := tx.UsageProjection(itemID)
	if err != nil {
		return nil, err
	}
	sessions, current := []usageSession{}, []usageSession{}
	for _, row := range rows {
		session, err := projectedUsage(row)
		if err != nil {
			return nil, err
		}
		sessions = append(sessions, session)
		if row.ExecutionID == executionID {
			current = append(current, session)
		}
	}
	execution, err := usageSubtotal(current)
	if err != nil {
		return nil, err
	}
	item, err := usageSubtotal(sessions)
	if err != nil {
		return nil, err
	}
	return map[string]any{"execution": execution, "item": item, "sessions": sessions,
		"overhead": "Captain/shared reviewer usage unallocated; not included",
		"credits":  "Unavailable unless explicitly supplied by an attributable provider source; never inferred from tokens",
		"capabilities": map[string]string{
			"copilot-app": "Session tokens and available provider credits from the authorized local usage aggregate",
			"codex":       "Exact-thread token counts and provider credit estimates when the local app-server exposes them",
			"claude-code": "Main-session and subagent token counts from local transcripts; no provider credits",
		}}, nil
}
