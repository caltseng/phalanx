package application

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

type pickupCaptain struct {
	ID           string
	Repositories map[string]*string
	RawPickup    json.RawMessage
	Runtime      string
	Account      string
}

type pickupContext struct {
	AllCaptains []storage.Captain
	Live        map[string]storage.Captain
	Captains    []pickupCaptain
	Holds       map[string]string
	admissionContext
	Admission map[Stage]*string
}

func pickupSnapshot(tx storage.Tx, now time.Time) (pickupContext, error) {
	result := pickupContext{Live: map[string]storage.Captain{}, Captains: []pickupCaptain{},
		Holds: map[string]string{}, Admission: map[Stage]*string{}}
	rows, live, err := liveSnapshot(tx, now)
	if err != nil {
		return result, err
	}
	result.AllCaptains, result.Live = rows, live
	ids := make([]string, 0, len(result.Live))
	for id := range result.Live {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	for _, id := range ids {
		row := result.Live[id]
		if row.State != "active" {
			continue
		}
		scope, err := captainScope(row)
		if err != nil {
			return result, err
		}
		runtime, account, err := captainDispatchScope(row)
		if err != nil {
			return result, err
		}
		result.Captains = append(result.Captains, pickupCaptain{ID: row.ID, Repositories: scope,
			RawPickup: json.RawMessage(row.PickupJSON), Runtime: runtime, Account: account})
	}
	holds, err := tx.ActiveCaptainHolds(timestamp(now.Add(-captainHoldDuration)))
	if err != nil {
		return result, err
	}
	for _, hold := range holds {
		if _, live := result.Live[hold.CaptainID]; live {
			result.Holds[hold.ExecutionID] = hold.Reason
		}
	}
	result.admissionContext, err = admissionSnapshot(tx, nil, now)
	if err != nil {
		return result, err
	}
	for _, stage := range []Stage{Development, SelfReview, ReportDrafting, ReportReview, ReportStorage, Publication, Delivery} {
		result.Admission[stage] = admissionReason(result.Capacity, result.Rework, stage)
	}
	return result, nil
}

type PickupDecision struct {
	Eligible   bool     `json:"eligible"`
	Code       string   `json:"code"`
	Reason     *string  `json:"reason"`
	CaptainIDs []string `json:"captain_ids,omitempty"`
	Trigger    string   `json:"trigger"`
}

func blockedPickup(code, reason, trigger string) PickupDecision {
	return PickupDecision{Code: code, Reason: &reason, Trigger: trigger}
}

func pickupDecision(row storage.QueueProjection, now time.Time, current pickupContext) (PickupDecision, error) {
	state, err := readState([]byte(row.StateJSON))
	if err != nil {
		return PickupDecision{}, err
	}
	return pickupDecisionForState(row, state, now, current)
}

func pickupDecisionForState(row storage.QueueProjection, state State, now time.Time, current pickupContext) (PickupDecision, error) {
	if state.Stopping != nil || state.PendingOutput != nil {
		return blockedPickup("closing", "Execution is stopping or finalizing", "Finish the pending finalization"), nil
	}
	if current.Capacity.Paused {
		return blockedPickup("paused", "Dispatch is paused", "The owner resumes dispatch"), nil
	}
	if row.DependencyWait != nil {
		var links []unmet
		if err := json.Unmarshal([]byte(*row.DependencyWait), &links); err != nil {
			return PickupDecision{}, err
		}
		if links == nil {
			return PickupDecision{}, fmt.Errorf("Stored dependency wait is not a list")
		}
		reason := "Persisted dependency wait requires reconciliation"
		if len(links) > 0 {
			pieces := []string{}
			for _, link := range links {
				if link.UpstreamID == "" || link.Reason == "" {
					return PickupDecision{}, fmt.Errorf("Stored dependency wait entry has no upstream id or reason")
				}
				pieces = append(pieces, link.UpstreamID+": "+link.Reason)
			}
			reason = "Waiting on dependency " + strings.Join(pieces, "; ")
		}
		return blockedPickup("dependency", reason, "Prerequisite milestone or dependency reconciliation"), nil
	}
	nowMS := now.UnixMicro() / 1000
	if row.RetryAt != nil && *row.RetryAt > nowMS {
		return blockedPickup("retry", fmt.Sprintf("Retry scheduled for %d ms since epoch", *row.RetryAt), "The retry delay elapses"), nil
	}
	if row.ReadySince == nil {
		return blockedPickup("not_ready", "Execution has no ready scheduling timestamp", "A Captain reconciles the execution's scheduling state"), nil
	}
	if *row.ReadySince > nowMS {
		return blockedPickup("not_ready", fmt.Sprintf("Execution scheduled for %d ms since epoch", *row.ReadySince), "The scheduling delay elapses"), nil
	}
	if hold := current.Holds[row.ID]; hold != "" {
		return blockedPickup("held", hold, "The Captain clears the hold or it expires"), nil
	}
	captains, unknown := []pickupCaptain{}, []string{}
	for _, captain := range current.Captains {
		if len(captain.Repositories) == 0 {
			unknown = append(unknown, captain.ID)
		} else {
			captains = append(captains, captain)
		}
	}
	if len(captains) == 0 && len(unknown) > 0 {
		return blockedPickup("uninitialized", "Captain pickup scope/readiness is uninitialized",
			"An updated Captain heartbeat publishes the current charter and readiness"), nil
	}
	if len(captains) == 0 {
		return blockedPickup("no_captain", "No live active Captain with pickup authority", "Start or heartbeat an authorized Captain"), nil
	}
	scoped := []pickupCaptain{}
	for _, captain := range captains {
		if _, exists := captain.Repositories[row.RepositoryID]; exists {
			scoped = append(scoped, captain)
		}
	}
	if len(scoped) == 0 {
		if len(unknown) > 0 {
			return blockedPickup("uninitialized", "Repository has no reported pickup scope; Captain scope/readiness is uninitialized: "+strings.Join(unknown, ", "),
				"An updated Captain heartbeat publishes the current charter and readiness"), nil
		}
		return blockedPickup("out_of_scope", "Repository "+row.RepositoryID+" is outside active Captain charter scope",
			"The owner assigns a Captain whose charter includes this repository"), nil
	}
	reasons, available := []string{}, []string{}
	for _, captain := range scoped {
		if reason := captain.Repositories[row.RepositoryID]; reason != nil {
			reasons = append(reasons, *reason)
		} else {
			available = append(available, captain.ID)
		}
	}
	if len(available) == 0 {
		return blockedPickup("repository_blocked", strings.Join(uniqueStrings(reasons), "; "),
			"Resolve the checkout mapping or owner trust blocker; heartbeat readiness"), nil
	}
	unpaused, paused := []string{}, []string{}
	for _, id := range available {
		captain := scopedCaptain(scoped, id)
		if pause := pausedScope(current.Capacity.PausedScopes, captain.Runtime, captain.Account); pause != nil {
			paused = append(paused, describePause(*pause))
		} else {
			unpaused = append(unpaused, id)
		}
	}
	if len(unpaused) == 0 {
		return blockedPickup("paused", strings.Join(uniqueStrings(paused), "; "),
			"The paused scope reaches its resume time or the owner resumes it, or a Captain in an unpaused scope takes the item"), nil
	}
	if waiting := current.Admission[Stage(row.Stage)]; waiting != nil {
		return blockedPickup("capacity", *waiting, "Capacity becomes available; a Captain retries admission"), nil
	}
	return PickupDecision{Eligible: true, Code: "eligible", CaptainIDs: unpaused,
		Trigger: "A Captain launches this item's writer"}, nil
}

func scopedCaptain(captains []pickupCaptain, id string) pickupCaptain {
	for _, captain := range captains {
		if captain.ID == id {
			return captain
		}
	}
	return pickupCaptain{}
}

// pausedScope returns the pause covering a Captain runtime and account, if any.
// A pause with no account covers every account of its runtime.
func pausedScope(pauses []storage.DispatchPause, runtime, account string) *storage.DispatchPause {
	if runtime == "" {
		return nil
	}
	for i := range pauses {
		if pauses[i].Runtime == runtime && (pauses[i].Account == "" || pauses[i].Account == account) {
			return &pauses[i]
		}
	}
	return nil
}

func describePause(pause storage.DispatchPause) string {
	scope := "runtime " + pause.Runtime
	if pause.Account != "" {
		scope += " account " + pause.Account
	}
	if pause.ResumeAt != nil {
		scope += " until " + *pause.ResumeAt
	}
	return "Dispatch is paused for " + scope + ": " + pause.Reason
}
