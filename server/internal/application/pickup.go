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
	ID                string
	Repositories      map[string]*string
	Initialized       bool
	RawPickup         json.RawMessage
	Runtime           string
	Account           string
	WorkspaceReadOnly bool
	LaunchBlocker     *string
}

const readOnlyPickup = "Workspace is read-only; use a separately authorized writable Captain"

type stalePickupCaptain struct {
	ID, Runtime, State, HeartbeatAt string
}

type pickupContext struct {
	AllCaptains []storage.Captain
	Live        map[string]storage.Captain
	Captains    []pickupCaptain
	StaleReady  map[string][]stalePickupCaptain
	Holds       map[string]string
	Handoffs    map[string]itemHandoff
	admissionContext
	Admission map[Stage]*string
}

func pickupSnapshot(tx storage.Tx, now time.Time) (pickupContext, error) {
	result := pickupContext{Live: map[string]storage.Captain{}, Captains: []pickupCaptain{},
		Admission: map[Stage]*string{}}
	rows, live, err := liveSnapshot(tx, now)
	if err != nil {
		return result, err
	}
	result.AllCaptains, result.Live = rows, live
	result.StaleReady, err = staleReadyPickup(rows, live)
	if err != nil {
		return result, err
	}
	ids := make([]string, 0, len(result.Live))
	for id := range result.Live {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	for _, id := range ids {
		row := result.Live[id]
		if row.State != "active" || onTrial(row, result.Live) {
			continue
		}
		pickup, err := captainPickup(row)
		if err != nil {
			return result, err
		}
		result.Captains = append(result.Captains, pickupCaptain{ID: row.ID, Repositories: pickup.Repositories,
			Initialized: pickup.CharterRepositories != nil,
			RawPickup:   json.RawMessage(row.PickupJSON), Runtime: pickup.runtime, Account: pickup.account,
			WorkspaceReadOnly: pickup.WorkspaceReadOnly, LaunchBlocker: pickup.LaunchBlocker})
	}
	if result.Holds, err = liveCaptainHolds(tx, live); err != nil {
		return result, err
	}
	if result.Handoffs, err = openHandoffs(tx); err != nil {
		return result, err
	}
	result.admissionContext, err = admissionSnapshot(tx, nil, now)
	if err != nil {
		return result, err
	}
	for _, stage := range []Stage{Development, SelfReview, ReportDrafting, ReportReview, ReportStorage, Publication, Delivery} {
		result.Admission[stage] = admissionReason(result.Capacity, stage)
	}
	return result, nil
}

// liveCaptainHolds maps held executions to their reasons. A hold lapses when its Captain is no longer live.
func liveCaptainHolds(tx storage.Tx, live map[string]storage.Captain) (map[string]string, error) {
	rows, err := tx.ActiveCaptainHolds()
	if err != nil {
		return nil, err
	}
	holds := map[string]string{}
	for _, hold := range rows {
		if _, ok := live[hold.CaptainID]; ok {
			holds[hold.ExecutionID] = hold.Reason
		}
	}
	return holds, nil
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

func describePickupCaptain(id, runtime string) string {
	if runtime == "" {
		runtime = "unknown runtime"
	}
	return fmt.Sprintf("Captain %s (%s)", id, runtime)
}

func staleReadyPickup(captains []storage.Captain, live map[string]storage.Captain) (map[string][]stalePickupCaptain, error) {
	ready := map[string][]stalePickupCaptain{}
	for _, captain := range captains {
		if captain.State == "ended" || captain.RegistryRemovalJSON != nil {
			continue
		}
		if _, exists := live[captain.ID]; exists {
			continue
		}
		pickup, err := captainPickup(captain)
		if err != nil {
			return nil, err
		}
		if pickup.WorkspaceReadOnly || pickup.LaunchBlocker != nil {
			continue
		}
		entry := stalePickupCaptain{ID: captain.ID, Runtime: pickup.runtime, State: captain.State, HeartbeatAt: captain.HeartbeatAt}
		for repositoryID, blocker := range pickup.Repositories {
			if blocker == nil {
				ready[repositoryID] = append(ready[repositoryID], entry)
			}
		}
	}
	return ready, nil
}

func blockedRepositoryPickup(captains []stalePickupCaptain, code, reason, trigger string) PickupDecision {
	reasons, recovery := []string{}, []string{}
	for _, captain := range captains {
		name := describePickupCaptain(captain.ID, captain.Runtime)
		reasons = append(reasons, fmt.Sprintf("%s last reported the repository ready but is stale (last heartbeat %s)",
			name, captain.HeartbeatAt))
		if captain.State == "ending" {
			recovery = append(recovery, "Complete the handoff from "+name+" and heartbeat its active successor")
		} else {
			recovery = append(recovery, "Heartbeat "+name+" to refresh repository readiness")
		}
	}
	if len(reasons) > 0 {
		reason += "; " + strings.Join(reasons, "; ")
		trigger = strings.Join(recovery, "; or ") + "; or " + trigger
	}
	return blockedPickup(code, reason, trigger)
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
		return blockedPickup("held", hold, "A Captain launches it, records another action or the version changes"), nil
	}
	stale, candidates := current.StaleReady[row.RepositoryID], current.Captains
	if handoff, exists := current.Handoffs[row.ID]; exists {
		// Only the Captain the owner chose picks it up while that Captain is live and active.
		for _, captain := range candidates {
			if captain.ID == handoff.DestinationCaptainID {
				stale, candidates = nil, []pickupCaptain{captain}
				break
			}
		}
	}
	captains, unknown := []pickupCaptain{}, []string{}
	for _, captain := range candidates {
		if !captain.Initialized && len(captain.Repositories) == 0 {
			unknown = append(unknown, describePickupCaptain(captain.ID, captain.Runtime))
		} else {
			captains = append(captains, captain)
		}
	}
	if len(captains) == 0 && len(unknown) > 0 {
		return blockedRepositoryPickup(stale, "uninitialized",
			strings.Join(unknown, ", ")+": pickup scope/readiness is uninitialized",
			"An updated Captain heartbeat publishes the current charter and readiness"), nil
	}
	if len(captains) == 0 {
		return blockedRepositoryPickup(stale, "no_captain",
			"No live active Captain with pickup authority", "Start or heartbeat an authorized Captain"), nil
	}
	scoped := []pickupCaptain{}
	for _, captain := range captains {
		if _, exists := captain.Repositories[row.RepositoryID]; exists {
			scoped = append(scoped, captain)
		}
	}
	if len(scoped) == 0 {
		return blockedRepositoryPickup(stale, "repository_blocked",
			"Registered repository "+row.RepositoryID+" has no checkout mapping on a live Captain runner",
			"Use `python -m phalanx onboard` on an eligible runner, then heartbeat its readiness"), nil
	}
	reasons, unpaused, paused := []string{}, []string{}, []string{}
	readOnly, launchBlocked := false, false
	for _, captain := range scoped {
		if reason := captain.Repositories[row.RepositoryID]; reason != nil {
			reasons = append(reasons, describePickupCaptain(captain.ID, captain.Runtime)+": "+*reason)
		} else if captain.WorkspaceReadOnly {
			reasons = append(reasons, describePickupCaptain(captain.ID, captain.Runtime)+": "+readOnlyPickup)
			readOnly = true
		} else if captain.LaunchBlocker != nil {
			reasons = append(reasons, describePickupCaptain(captain.ID, captain.Runtime)+": "+*captain.LaunchBlocker)
			launchBlocked = true
		} else if pause := findPause(current.Capacity.PausedScopes, captain.Runtime, captain.Account, true); pause != nil {
			paused = append(paused, describePause(*pause))
		} else {
			unpaused = append(unpaused, captain.ID)
		}
	}
	if len(unpaused) == 0 && len(paused) == 0 {
		if launchBlocked {
			return blockedRepositoryPickup(stale, "repository_blocked", strings.Join(reasons, "; "),
				"Resolve the reported launch blocker and heartbeat that Captain, or use another eligible Captain"), nil
		}
		if readOnly {
			return blockedRepositoryPickup(stale, "repository_blocked", strings.Join(reasons, "; "),
				"Start or heartbeat an authorized writable Captain with a verified checkout and native trust"), nil
		}
		return blockedRepositoryPickup(stale, "repository_blocked", strings.Join(reasons, "; "),
			"Use `python -m phalanx onboard` to repair checkout placement, or resolve native trust in the runtime; then heartbeat readiness"), nil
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

// findPause can treat an empty pause account as covering every account of its runtime.
func findPause(pauses []storage.DispatchPause, runtime, account string, wildcard bool) *storage.DispatchPause {
	if wildcard && runtime == "" {
		return nil
	}
	for i := range pauses {
		if pauses[i].Runtime == runtime && (pauses[i].Account == account || (wildcard && pauses[i].Account == "")) {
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
