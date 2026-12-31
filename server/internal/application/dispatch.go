package application

import (
	"context"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func (a *App) DispatchSettings(ctx context.Context) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock()
		view, err := admissionSnapshot(tx, nil, now)
		if err != nil {
			return err
		}
		result = withQuotaFreshness(view.Capacity, now)
		return nil
	})
	return result, err
}

func (a *App) SetDispatch(ctx context.Context, request contract.DispatchUpdate) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		current, err := tx.DispatchSettings(timestamp(a.Clock()))
		if err != nil {
			return err
		}
		total, building := request.MaxWriters, request.MaxBuildingWriters
		expectedTotal, expectedBuilding := current.MaxWriters, current.MaxBuildingWriters
		if total != nil {
			expectedTotal = *total
		}
		if building != nil {
			expectedBuilding = *building
		}
		if expectedBuilding > expectedTotal {
			return &Conflict{"Building writers must be less than or equal to Total writers; update both limits together"}
		}
		if err := tx.UpdateDispatch(request.Paused, total, building); err != nil {
			return err
		}
		if scope := request.PauseScope; scope != nil {
			if err := tx.PauseDispatchScope(scope.Runtime, scope.Account, scope.Reason, timestamp(a.Clock()), nil); err != nil {
				return err
			}
		}
		if scope := request.ResumeScope; scope != nil {
			if err := tx.ResumeDispatchScope(scope.Runtime, scope.Account); err != nil {
				return err
			}
		}
		if threshold := request.QuotaPausePercent; threshold != nil {
			if *threshold == 0 {
				threshold = nil
			}
			if err := tx.SetQuotaPausePercent(threshold); err != nil {
				return err
			}
		}
		now := a.Clock()
		view, err := admissionSnapshot(tx, nil, now)
		if err != nil {
			return err
		}
		result = withQuotaFreshness(view.Capacity, now)
		return nil
	})
	return result, err
}
