package application

import (
	"context"
	"strconv"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func requireItem(tx storage.Tx, itemID string) error {
	_, err := tx.Item(itemID)
	if err == storage.ErrNotFound {
		return &Missing{"Work item not found"}
	}
	return err
}

func requireExecution(tx storage.Tx, itemID, executionID string) error {
	_, err := executionRow(tx, itemID, executionID)
	return err
}

func executionRow(tx storage.Tx, itemID, executionID string) (storage.Execution, error) {
	row, err := tx.Execution(itemID, executionID)
	if err == storage.ErrNotFound {
		return row, &Missing{"Execution not found"}
	}
	return row, err
}

func (a *App) History(ctx context.Context, itemID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if err := requireItem(tx, itemID); err != nil {
			return err
		}
		history, err := tx.Executions(itemID)
		if err != nil {
			return err
		}
		result = history
		return nil
	})
	return result, err
}

func (a *App) Timeline(ctx context.Context, itemID, executionID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if err := requireExecution(tx, itemID, executionID); err != nil {
			return err
		}
		events, err := tx.Timeline(executionID)
		if err != nil {
			return err
		}
		result = events
		return nil
	})
	return result, err
}

func (a *App) Draft(ctx context.Context, itemID, executionID, revision string) (string, error) {
	var result string
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if err := requireExecution(tx, itemID, executionID); err != nil {
			return err
		}
		var err error
		result, err = tx.Draft(executionID, revision)
		if err == storage.ErrNotFound {
			return &Missing{"Report draft not found"}
		}
		return err
	})
	return result, err
}

func (a *App) DisplayTitle(ctx context.Context, itemID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		result, err = displayTitle(tx, itemID)
		return err
	})
	return result, err
}

func displayTitle(tx storage.Tx, itemID string) (any, error) {
	if err := requireItem(tx, itemID); err != nil {
		return nil, err
	}
	title, err := tx.Title(itemID)
	if err != nil {
		return nil, err
	}
	return title, nil
}

func (a *App) SetDisplayTitle(ctx context.Context, itemID string, request contract.DisplayTitle, key string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "display-title:"+itemID, &key, request, func() (any, error) {
			if err := requireItem(tx, itemID); err != nil {
				return nil, err
			}
			current, err := tx.Title(itemID)
			if err != nil {
				return nil, err
			}
			if strconv.FormatInt(current.Revision, 10) != string(request.ExpectedRevision) {
				return nil, &Conflict{"Display title revision has changed"}
			}
			if err := tx.InsertTitle(itemID, current.Revision+1, request.Title, timestamp(a.Clock())); err != nil {
				return nil, err
			}
			return displayTitle(tx, itemID)
		})
		return err
	})
	return result, err
}
