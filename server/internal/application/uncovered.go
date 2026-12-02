package application

import (
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// coverageScopes returns the charter scopes of live active Captains.
func coverageScopes(tx storage.Tx, now time.Time) ([]pickupCaptain, error) {
	_, live, err := liveSnapshot(tx, now)
	if err != nil {
		return nil, err
	}
	captains := []pickupCaptain{}
	for _, row := range live {
		if row.State != "active" {
			continue
		}
		scope, err := captainScope(row)
		if err != nil {
			return nil, err
		}
		captains = append(captains, pickupCaptain{ID: row.ID, Repositories: scope})
	}
	return captains, nil
}

// uncoveredRepository is true only when initialized live active Captains exist and none charters the repository.
func uncoveredRepository(repositoryID string, captains []pickupCaptain) bool {
	if len(captains) == 0 {
		return false
	}
	for _, captain := range captains {
		if len(captain.Repositories) == 0 {
			return false
		}
		if _, exists := captain.Repositories[repositoryID]; exists {
			return false
		}
	}
	return true
}

func uncoveredWarning(repositoryID string) string {
	return "Repository " + repositoryID + " is outside every live Captain's charter scope, so no Captain will pick up this item. It is waiting in the owner inbox."
}

// parkUncovered moves a queued execution in an uncovered repository into an owner input wait.
func (a *App) parkUncovered(tx storage.Tx, itemID, executionID, repositoryID string) error {
	row, err := tx.Execution(itemID, executionID)
	if err != nil {
		return err
	}
	state, err := readState(row.State)
	if err != nil {
		return err
	}
	if state.Status != Queued || state.Stopping != nil || state.PendingOutput != nil {
		return nil
	}
	prompt := "Repository " + repositoryID + " is outside every live Captain's charter scope, so no Captain will pick up this item. Extend a Captain charter to include " + repositoryID + " and reply to requeue it, or cancel the item."
	question := map[string]any{
		"prompt":  prompt,
		"options": []string{"Extend a Captain charter to cover " + repositoryID + ", then reply", "Cancel the item"},
		"handoff": "Queued in stage " + string(state.Stage) + " with no covering Captain. A reply requeues the same stage; if the repository is still uncovered the next Captain wake asks again.",
	}
	_, err = a.apply(tx, itemID, row, state, Uncovered, map[string]any{"repository_id": repositoryID, "question": question},
		DecisionOptions{Wait: &Wait{prompt, "owner reply"}}, nil, nil)
	return err
}

// parkUncoveredQueue surfaces runnable queued work that no live Captain charter covers.
func (a *App) parkUncoveredQueue(tx storage.Tx, now time.Time) error {
	captains, err := coverageScopes(tx, now)
	if err != nil || len(captains) == 0 {
		return err
	}
	holds, err := tx.ActiveCaptainHolds(timestamp(now.Add(-captainHoldDuration)))
	if err != nil {
		return err
	}
	live := map[string]bool{}
	for _, captain := range captains {
		live[captain.ID] = true
	}
	held := map[string]bool{}
	for _, hold := range holds {
		held[hold.ExecutionID] = held[hold.ExecutionID] || live[hold.CaptainID]
	}
	rows, err := tx.OverdueQueue(now.UnixMilli())
	if err != nil {
		return err
	}
	for _, row := range rows {
		if held[row.ID] || !uncoveredRepository(row.RepositoryID, captains) {
			continue
		}
		if err := a.parkUncovered(tx, row.ItemID, row.ID, row.RepositoryID); err != nil {
			return err
		}
	}
	return nil
}
