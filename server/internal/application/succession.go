package application

import (
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	// handoffStartScope receipts hold when a Captain that is still active first saved a handoff note.
	handoffStartScope = "captain-handoff-start"
	// successorTrialLimit is how long a successor may take to prove itself before the owner is told.
	successorTrialLimit = 30 * time.Minute
	// successorWakes matches SUCCESSOR_WAKES in phalanx/shift.py. A second wake also proves that
	// the first one's turn finished.
	successorWakes = 2
)

// handingOff reports whether a Captain is ending, or stays on shift while its successor is on trial.
func handingOff(row storage.Captain) bool {
	return row.State == "ending" || row.State == "active" && present(row.HandoffNote)
}

// onTrial reports whether a Captain's predecessor began a handoff and still coordinates. Until it
// leaves or goes stale, the successor only proves that it can work, so the two never coordinate the
// same work. A predecessor replaced without a handoff can't put its replacement on trial.
func onTrial(row storage.Captain, live map[string]storage.Captain) bool {
	if row.ParentID == nil {
		return false
	}
	parent, ok := live[*row.ParentID]
	return ok && parent.State == "active" && handingOff(parent)
}

func requireOffTrial(tx storage.Tx, row storage.Captain, now time.Time) error {
	if row.ParentID == nil {
		return nil
	}
	parent, err := tx.Captain(*row.ParentID)
	if err == storage.ErrNotFound || err == nil && parent.RegistryRemovalJSON != nil {
		return nil
	}
	if err != nil {
		return err
	}
	coordinating, err := captainCoordinating(parent, now)
	if err == nil && coordinating && handingOff(parent) {
		return &Conflict{"Captain " + row.ID + " is on trial: its predecessor " + parent.ID +
			" stays on shift and covers the work until this Captain's handoff completes"}
	}
	return err
}

func recordHandoffStart(tx storage.Tx, id, now string) error {
	if _, err := tx.Receipt(handoffStartScope, id); err != storage.ErrNotFound {
		return err
	}
	body, err := contract.Canonical(now)
	if err != nil {
		return err
	}
	return tx.SaveReceipt(handoffStartScope, id, contract.Digest(id), body)
}

// successorProblem says why a retiring Captain's successors can't take over yet, or "" if one can.
func successorProblem(captain storage.Captain, successors []storage.Captain, live map[string]storage.Captain) (string, error) {
	open, current := []storage.Captain{}, []storage.Captain{}
	for _, row := range successors {
		if row.State == "ended" {
			continue
		}
		open = append(open, row)
		if _, ok := live[row.ID]; ok {
			current = append(current, row)
		}
	}
	switch {
	case len(successors) == 0:
		return "no successor has registered", nil
	case len(open) == 0:
		return "its successor ended before taking over", nil
	case len(current) > 1:
		return fmt.Sprintf("%d successors are running, so none can take over", len(current)), nil
	case len(current) == 1:
		open = current
	}
	successor := open[0]
	for _, row := range open {
		if row.CreatedAt > successor.CreatedAt {
			successor = row
		}
	}
	own, err := captainPickup(captain)
	if err != nil {
		return "", err
	}
	pickup, err := captainPickup(successor)
	if err != nil {
		return "", err
	}
	problems := []string{}
	if successor.State != "active" {
		problems = append(problems, "it is already ending its own shift")
	}
	if pickup.WorkspaceReadOnly && !own.WorkspaceReadOnly {
		problems = append(problems, "its workspace is read-only")
	}
	if pickup.LaunchBlocker != nil {
		problems = append(problems, strings.TrimSuffix(*pickup.LaunchBlocker, "."))
	}
	if len(current) == 0 {
		problems = append(problems, "it stopped reporting after "+successor.HeartbeatAt)
	}
	if successor.WakeCount < successorWakes {
		problems = append(problems, fmt.Sprintf("it recorded %d of %d wakes, so its turn may be waiting at a prompt",
			successor.WakeCount, successorWakes))
	}
	return strings.Join(problems, "; "), nil
}

// usableCaptain reports whether any Captain can coordinate now.
func usableCaptain(live map[string]storage.Captain) (bool, error) {
	for _, row := range live {
		if row.State != "active" || onTrial(row, live) {
			continue
		}
		pickup, err := captainPickup(row)
		if err != nil {
			return false, err
		}
		if !pickup.WorkspaceReadOnly && pickup.LaunchBlocker == nil {
			return true, nil
		}
	}
	return false, nil
}

// successorFlags tells the owner once when a handoff can't complete. The flag clears itself as soon
// as the successor proves itself or the retiring Captain leaves.
func successorFlags(tx storage.Tx, now time.Time, current pickupContext) ([]FlagView, error) {
	successors := map[string][]storage.Captain{}
	for _, row := range current.AllCaptains {
		if row.ParentID != nil {
			successors[*row.ParentID] = append(successors[*row.ParentID], row)
		}
	}
	usable, err := usableCaptain(current.Live)
	if err != nil {
		return nil, err
	}
	result := []FlagView{}
	for _, row := range current.AllCaptains {
		if row.State != "active" || !present(row.HandoffNote) {
			continue
		}
		_, live := current.Live[row.ID]
		// A lost Captain matters to the owner only while nobody can work. captain_stale covers the rest.
		if !live && (usable || len(successors[row.ID]) == 0) {
			continue
		}
		receipt, err := tx.Receipt(handoffStartScope, row.ID)
		if err == storage.ErrNotFound {
			continue
		}
		if err != nil {
			return nil, err
		}
		var stamp string
		if err := json.Unmarshal([]byte(receipt.Response), &stamp); err != nil {
			return nil, err
		}
		started, err := time.Parse(time.RFC3339Nano, stamp)
		if err != nil {
			return nil, err
		}
		due := started.Add(successorTrialLimit)
		if now.Before(due) {
			continue
		}
		problem, err := successorProblem(row, successors[row.ID], current.Live)
		if err != nil {
			return nil, err
		}
		if problem == "" {
			continue
		}
		state := "The retiring Captain stays on shift because its successor can't take over: "
		if !live {
			state = "The retiring Captain stopped reporting and its successor can't take over: "
		}
		result = append(result, serverFlag("successor_blocked", firstRunes(state+problem, 16000),
			"Open the successor's session, answer any waiting prompt and give it the folder and app-server access "+
				"its predecessor has, or close it and start one that has them. Only you can change those settings",
			timestamp(due), contract.FlagKey{CaptainID: row.ID}, true))
	}
	return result, nil
}
