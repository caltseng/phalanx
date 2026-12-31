package application

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const SoakObserved Event = "soak_observed"

type Soak struct {
	contract.QuarantineMonitor
	Streaks    []int64 `json:"streaks"`
	LastRun    int64   `json:"last_run"`
	LastNumber int64   `json:"last_run_number"`
	Action     string  `json:"action,omitempty"`
}

func startSoak(state State, monitor contract.QuarantineMonitor, now time.Time) State {
	state.Soak = &Soak{QuarantineMonitor: monitor, Streaks: make([]int64, len(monitor.Tests))}
	state.Status = WaitingForExternal
	state.Wait = state.Soak.wait(now)
	return state
}

func monitoringQuarantine(state State) bool {
	return state.Soak != nil && state.Soak.Action == "" && state.Status == WaitingForExternal &&
		state.Stage == Development && state.Stopping == nil && state.PendingOutput == nil && state.ExternalHold == nil
}

func activeQuarantine(state State) *Soak {
	if monitoringQuarantine(state) || state.Soak != nil && state.Soak.Action != "" {
		return state.Soak
	}
	return nil
}

func (soak Soak) wait(now time.Time) *Wait {
	counts := make([]string, len(soak.Tests))
	for i, test := range soak.Tests {
		counts[i] = fmt.Sprintf("%s (%s): %d/%d", test.Test, test.Runner, soak.Streaks[i], soak.Required)
	}
	last := "none"
	if soak.LastRun != 0 {
		last = fmt.Sprint(soak.LastRun)
	}
	next := now.UTC().Truncate(2 * time.Hour).Add(2 * time.Hour)
	return &Wait{firstRunes(fmt.Sprintf("Quarantine soak: %s. Last counted run: %s. Next scheduled batch: %s.",
		strings.Join(counts, "; "), last, next.Format(time.RFC3339)), 16000), "An attributed failure or all streaks complete"}
}

func observeSoak(state State, observation contract.SoakObservation, now time.Time) (State, error) {
	if !monitoringQuarantine(state) {
		return State{}, &Conflict{"This execution is not monitoring a quarantine soak"}
	}
	if observation.Attempt != 1 || observation.RunNumber <= state.Soak.LastNumber || len(observation.Results) == 0 {
		return state, nil
	}
	monitor := *state.Soak
	monitor.Streaks = append([]int64(nil), monitor.Streaks...)
	index := make(map[contract.QuarantineTest]int, len(monitor.Tests))
	for i, test := range monitor.Tests {
		index[test] = i
	}
	type sample struct {
		contract.QuarantineTest
		replica int64
	}
	seen := map[sample]bool{}
	failures := map[int]bool{}
	for _, result := range observation.Results {
		i, ok := index[result.QuarantineTest]
		if !ok {
			continue
		}
		key := sample{result.QuarantineTest, result.Replica}
		if seen[key] {
			return State{}, &Conflict{"Duplicate soak result for the same test and fresh runner"}
		}
		seen[key] = true
		if result.Outcome == "fail" {
			failures[i] = true
		} else if monitor.Streaks[i] < monitor.Required {
			monitor.Streaks[i]++
		}
	}
	if len(seen) == 0 {
		return state, nil
	}
	monitor.LastRun = observation.RunID
	monitor.LastNumber = observation.RunNumber
	state.Soak = &monitor
	for i := range failures {
		monitor.Streaks[i] = 0
	}
	complete := true
	for _, count := range monitor.Streaks {
		complete = complete && count >= monitor.Required
	}
	if len(failures) != 0 {
		monitor.Action = "investigate"
		var failed []string
		for i, test := range monitor.Tests {
			if failures[i] {
				failed = append(failed, fmt.Sprintf("%s (%s)", test.Test, test.Runner))
			}
		}
		note := firstRunes(fmt.Sprintf("Investigate %s in Actions run %d. Merge the fix without removing any quarantine, then re-enroll using the verified merge revision and timestamp.", strings.Join(failed, "; "), monitor.LastRun), 16000)
		state.Findings = &note
	} else if complete {
		monitor.Action = "reenable"
		note := fmt.Sprintf("Soak completed through Actions run %d. Remove the quarantine marker and registry entry under normal review and CI.", monitor.LastRun)
		state.Findings = &note
	}

	if monitor.Action != "" {
		return queue(state, Development), nil
	}
	state.Wait = monitor.wait(now)
	return state, nil
}

func quarantineFlags(tx storage.Tx, now time.Time, executionID string) ([]FlagView, error) {
	rows, err := tx.QuarantineWaits(executionID)
	if err != nil {
		return nil, err
	}
	var flags []FlagView
	for _, row := range rows {
		state, err := readState([]byte(row.StateJSON))
		if err != nil {
			return nil, err
		}
		if !monitoringQuarantine(state) {
			continue
		}
		merged, err := time.Parse(time.RFC3339Nano, state.Soak.MergedAt)
		if err != nil {
			return nil, err
		}
		deadline := merged.Add(24 * time.Hour)
		if now.Before(deadline) {
			continue
		}
		flags = append(flags, serverFlag("quarantine_soak_overdue",
			"At least one quarantine streak is incomplete 24 hours after the fix merged. "+state.Soak.wait(now).Reason,
			"Check main's Quarantine soak runs for missing runner artifacts or missing test outcomes. Restore evidence collection or dispatch one shared batch; do not clear a quarantine without the required passes.",
			timestamp(deadline), contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ExecutionID}, false))
	}
	return flags, nil
}

func (a *App) RecordSoak(ctx context.Context, itemID, executionID string, observation contract.SoakObservation) (any, error) {
	var result storage.Execution
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, state, err := checkCurrent(tx, itemID, executionID, observation.ExpectedVersion)
		if err != nil {
			return err
		}
		result, err = a.apply(tx, itemID, row, state, SoakObserved, observation,
			DecisionOptions{SoakObservation: &observation, ObservedAt: a.Clock()}, nil, nil)
		return err
	})
	return result, err
}
