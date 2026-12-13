package application

import "github.com/caltseng/phalanx/server/internal/storage"

// Requeue only the server's obsolete coverage questions, never a writer or owner decision.
func (a *App) recoverUncovered(tx storage.Tx, captainID string, readiness map[string]*string, verifiedTargets []string) error {
	ready := map[string]bool{}
	for repositoryID, reason := range readiness {
		if reason == nil {
			ready[repositoryID] = true
		}
	}
	if len(ready) == 0 {
		return nil
	}
	verified := map[string]bool{}
	for _, id := range verifiedTargets {
		verified[id] = true
	}
	waits, err := tx.UncoveredWaits()
	if err != nil {
		return err
	}
	for _, wait := range waits {
		if !ready[wait.RepositoryID] || (present(wait.TargetBranch) && !verified[wait.ExecutionID]) {
			continue
		}
		row, err := tx.CurrentExecution(wait.ItemID)
		if err != nil {
			return err
		}
		if row.ID != wait.ExecutionID || row.Version != wait.Version {
			continue
		}
		state, err := readState(row.State)
		if err != nil {
			return err
		}
		if state.Stopping != nil || state.PendingOutput != nil {
			continue
		}
		outstanding, err := tx.HasOutstandingWork(row.ID)
		if err != nil {
			return err
		}
		if outstanding {
			continue
		}
		if _, err := a.apply(tx, wait.ItemID, row, state, CoverageRecovered, map[string]any{
			"captain_id": captainID, "repository_id": wait.RepositoryID, "wait_version": row.Version,
		}, DecisionOptions{}, nil, nil); err != nil {
			return err
		}
	}
	return nil
}
