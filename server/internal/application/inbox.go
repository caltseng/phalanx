package application

import (
	"context"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func (a *App) Inbox(ctx context.Context, query contract.InboxQuery) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		entries, err := tx.Inbox(query.Limit, query.AfterTime, query.AfterID)
		if err != nil {
			return err
		}
		result = entries
		return nil
	})
	return result, err
}
