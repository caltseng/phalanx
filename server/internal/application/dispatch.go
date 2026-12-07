package application

import (
	"context"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func (a *App) DispatchSettings(ctx context.Context) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		settings, err := tx.DispatchSettings(timestamp(a.Clock()))
		if err != nil {
			return err
		}
		result = withQuotaFreshness(settings, a.Clock())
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
		var total, building *int64
		if request.MaxWriters != nil {
			value, err := request.MaxWriters.Int64()
			if err != nil {
				return err
			}
			total = &value
		}
		if request.MaxBuildingWriters != nil {
			value, err := request.MaxBuildingWriters.Int64()
			if err != nil {
				return err
			}
			building = &value
		}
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
		if request.QuotaPausePercent != nil {
			percent, err := request.QuotaPausePercent.Int64()
			if err != nil {
				return err
			}
			var threshold *int64
			if percent > 0 {
				threshold = &percent
			}
			if err := tx.SetQuotaPausePercent(threshold); err != nil {
				return err
			}
		}
		current, err = tx.DispatchSettings(timestamp(a.Clock()))
		if err != nil {
			return err
		}
		result = withQuotaFreshness(current, a.Clock())
		return nil
	})
	return result, err
}
