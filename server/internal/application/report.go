package application

import (
	"context"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (a *App) Report(ctx context.Context, itemID, executionID string) (string, error) {
	var result string
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if err := requireExecution(tx, itemID, executionID); err != nil {
			return err
		}
		status, err := tx.ExecutionStatus(executionID)
		if err != nil {
			return err
		}
		if !Terminal(Status(status)) {
			return &Missing{"Stored report not found"}
		}
		result, err = tx.Report(executionID)
		if err == storage.ErrNotFound {
			return &Missing{"Stored report not found"}
		}
		return err
	})
	return result, err
}
