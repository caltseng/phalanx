package application

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	wakeCreatorLease = 5 * time.Second
	wakeDrainLease   = 45 * time.Second
	wakeLostGrace    = 60 * time.Second
)

var ErrWakeDrainLost = errors.New("maintenance drain fence lost")

var ErrWakeTaskRetry = errors.New("maintenance task delivery must retry")

// WakeCreation may be sent to the dispatcher only after its reservation commits.
type WakeCreation struct {
	Generation string
	Deadline   time.Time
	creator    string
}

type WakeDrain struct{ generation, attempt string }

func liveWake(until *int64, now int64) bool { return until != nil && *until > now }

func matchesWake(id *string, expected string) bool { return id != nil && *id == expected }

func clearWake(w *storage.MaintenanceWake) {
	*w = storage.MaintenanceWake{RequestedEpoch: w.RequestedEpoch, StartedEpoch: w.StartedEpoch, PendingEpochs: w.PendingEpochs}
}

func (a *App) writeWake(ctx context.Context, write func(storage.Tx, *storage.MaintenanceWake, int64) error) error {
	return a.Store.Write(ctx, func(tx storage.Tx) error {
		w, err := tx.MaintenanceWake()
		if err != nil {
			return err
		}
		return write(tx, &w, a.Clock().UnixMilli())
	})
}

func desiredWake(tx storage.Tx, w *storage.MaintenanceWake, now int64) (*int64, error) {
	jobs, audit, err := tx.HasDependencyJobs()
	if err != nil {
		return nil, err
	}
	if jobs || audit || len(w.PendingEpochs) != 0 {
		return &now, nil
	}
	due, err := tx.EarliestFinalization()
	if err != nil || due == nil {
		return nil, err
	}
	at := max(now, time.Unix(*due, 0).UnixMilli())
	return &at, nil
}

func reserveWake(w *storage.MaintenanceWake, at int64) error {
	generation, err := randomID()
	if err != nil {
		return err
	}
	clearWake(w)
	w.Generation, w.DeadlineMS = &generation, &at
	return nil
}

func scheduleWake(tx storage.Tx, w *storage.MaintenanceWake, now int64, at *int64) (*WakeCreation, error) {
	if liveWake(w.DrainUntilMS, now) {
		return nil, nil
	}
	if at == nil {
		if w.Generation == nil {
			return nil, nil
		}
		clearWake(w)
		return nil, tx.SaveMaintenanceWake(*w)
	}
	if w.Generation == nil || w.Drain != nil || *at < *w.DeadlineMS ||
		now-*w.DeadlineMS >= wakeLostGrace.Milliseconds() {
		if err := reserveWake(w, *at); err != nil {
			return nil, err
		}
	}
	if w.Confirmed || liveWake(w.CreatorUntilMS, now) {
		return nil, nil
	}
	return claimWakeCreator(tx, w, now)
}

func claimWakeCreator(tx storage.Tx, w *storage.MaintenanceWake, now int64) (*WakeCreation, error) {
	creator, err := randomID()
	if err != nil {
		return nil, err
	}
	expires := now + wakeCreatorLease.Milliseconds()
	w.Creator, w.CreatorUntilMS = &creator, &expires
	return &WakeCreation{*w.Generation, time.UnixMilli(*w.DeadlineMS), creator}, tx.SaveMaintenanceWake(*w)
}

// ReserveMaintenanceWake rescans committed work after a producer's transaction.
func (a *App) ReserveMaintenanceWake(ctx context.Context) (*WakeCreation, error) {
	var creation *WakeCreation
	err := a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		at, err := desiredWake(tx, w, now)
		if err != nil {
			return err
		}
		creation, err = scheduleWake(tx, w, now, at)
		return err
	})
	if err != nil {
		return nil, err
	}
	return creation, nil
}

// CompleteWakeCreation releases the creator; acknowledge only a confirmed
// create, not a transport timeout or ALREADY_EXISTS response.
func (a *App) CompleteWakeCreation(ctx context.Context, creation WakeCreation, confirmed bool) error {
	return a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		if !matchesWake(w.Generation, creation.Generation) || !matchesWake(w.Creator, creation.creator) ||
			!liveWake(w.CreatorUntilMS, now) {
			return nil
		}
		w.Confirmed, w.Creator, w.CreatorUntilMS = confirmed, nil, nil
		return tx.SaveMaintenanceWake(*w)
	})
}

func claimWake(tx storage.Tx, w *storage.MaintenanceWake, now int64) (*WakeDrain, error) {
	attempt, err := randomID()
	if err != nil {
		return nil, err
	}
	expires := now + wakeDrainLease.Milliseconds()
	w.Creator, w.CreatorUntilMS = nil, nil
	w.Drain, w.DrainUntilMS = &attempt, &expires
	return &WakeDrain{*w.Generation, attempt}, tx.SaveMaintenanceWake(*w)
}

// ClaimMaintenanceTask is for a transport-authenticated task. A direct
// predecessor can retry creation of the reserved successor, but cannot drain it.
// Two nil results without error mean the delivery can be acknowledged as a no-op.
func (a *App) ClaimMaintenanceTask(ctx context.Context, generation string) (*WakeDrain, *WakeCreation, error) {
	var drain *WakeDrain
	var creation *WakeCreation
	err := a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		if !matchesWake(w.Generation, generation) {
			if !matchesWake(w.Predecessor, generation) || w.Confirmed || w.Drain != nil {
				return nil
			}
			if liveWake(w.CreatorUntilMS, now) {
				return ErrWakeTaskRetry
			}
			var err error
			creation, err = claimWakeCreator(tx, w, now)
			return err
		}
		if liveWake(w.DrainUntilMS, now) {
			return nil
		}
		if *w.DeadlineMS > now {
			at, err := desiredWake(tx, w, now)
			if err != nil {
				return err
			}
			if at == nil || *at > now {
				return ErrWakeTaskRetry
			}
		}
		w.Confirmed = true // The task itself is evidence of delivery.
		var err error
		drain, err = claimWake(tx, w, now)
		return err
	})
	if err != nil {
		return nil, nil, err
	}
	return drain, creation, nil
}

// ClaimMaintenanceSweep is for a transport-authenticated scheduler. A sweep
// takes due work directly, or returns a creation for future work, never both.
func (a *App) ClaimMaintenanceSweep(ctx context.Context) (*WakeDrain, *WakeCreation, error) {
	var drain *WakeDrain
	var creation *WakeCreation
	err := a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		if liveWake(w.DrainUntilMS, now) {
			return nil
		}
		at, err := desiredWake(tx, w, now)
		if err != nil {
			return err
		}
		if at == nil || *at > now {
			creation, err = scheduleWake(tx, w, now, at)
			return err
		}
		if err := reserveWake(w, now); err != nil {
			return err
		}
		drain, err = claimWake(tx, w, now)
		return err
	})
	if err != nil {
		return nil, nil, err
	}
	return drain, creation, nil
}

func (a *App) writeDrain(ctx context.Context, drain WakeDrain, write func(storage.Tx, *storage.MaintenanceWake, int64) error) error {
	return a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		if !matchesWake(w.Generation, drain.generation) || !matchesWake(w.Drain, drain.attempt) ||
			!liveWake(w.DrainUntilMS, now) {
			return ErrWakeDrainLost
		}
		return write(tx, w, now)
	})
}

func (a *App) ReleaseMaintenanceDrain(ctx context.Context, drain WakeDrain) error {
	return a.writeDrain(ctx, drain, func(tx storage.Tx, w *storage.MaintenanceWake, _ int64) error {
		w.Drain, w.DrainUntilMS = nil, nil
		return tx.SaveMaintenanceWake(*w)
	})
}

func (a *App) FinishMaintenanceDrain(ctx context.Context, drain WakeDrain) (*WakeCreation, error) {
	var creation *WakeCreation
	err := a.writeDrain(ctx, drain, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		at, err := desiredWake(tx, w, now)
		if err != nil {
			return err
		}
		if at == nil {
			clearWake(w)
			return tx.SaveMaintenanceWake(*w)
		}
		if err := reserveWake(w, *at); err != nil {
			return err
		}
		w.Predecessor = &drain.generation
		creation, err = claimWakeCreator(tx, w, now)
		return err
	})
	if err != nil {
		return nil, err
	}
	return creation, nil
}

// StartMaintenanceReconciliation is the opt-in PostgreSQL startup path. A
// restore or repair must supply an epoch newer than any previously deployed.
func (a *App) StartMaintenanceReconciliation(ctx context.Context, epoch int64) error {
	if epoch <= 0 {
		return errors.New("maintenance audit epoch must be positive")
	}
	return a.writeWake(ctx, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		if err := backfillCancellations(tx); err != nil {
			return fmt.Errorf("backfill cancellation metadata: %w", err)
		}
		if epoch <= w.RequestedEpoch {
			return nil
		}
		w.RequestedEpoch = epoch
		w.PendingEpochs = append(w.PendingEpochs, epoch)
		clearWake(w)
		cursor, err := tx.DependencyAuditCursor()
		if err != nil {
			return err
		}
		if cursor == nil {
			if err := startWakeAudit(tx, w, now); err != nil {
				return err
			}
		}
		return tx.SaveMaintenanceWake(*w)
	})
}

func startWakeAudit(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
	if err := tx.StartDependencyAudit(); err != nil {
		return err
	}
	w.StartedEpoch, w.PendingEpochs = w.PendingEpochs[0], w.PendingEpochs[1:]
	return auditBatch(tx, now)
}

func (a *App) ProcessMaintenanceAudit(ctx context.Context, drain WakeDrain) error {
	return a.writeDrain(ctx, drain, func(tx storage.Tx, w *storage.MaintenanceWake, now int64) error {
		cursor, err := tx.DependencyAuditCursor()
		if err != nil {
			return err
		}
		if cursor != nil {
			return auditBatch(tx, now)
		}
		if len(w.PendingEpochs) == 0 {
			return nil
		}
		if err := startWakeAudit(tx, w, now); err != nil {
			return err
		}
		return tx.SaveMaintenanceWake(*w)
	})
}

func (a *App) ProcessMaintenanceDependencyJob(ctx context.Context, drain WakeDrain) error {
	return a.writeDrain(ctx, drain, func(tx storage.Tx, _ *storage.MaintenanceWake, _ int64) error {
		upstream, cursor, err := tx.FirstDependencyJob()
		if err != nil || upstream == "" {
			return err
		}
		return refreshDependents(tx, upstream, cursor, a.Clock())
	})
}

func (a *App) ProcessMaintenanceFinalization(ctx context.Context, drain WakeDrain, executionID string) error {
	return a.writeDrain(ctx, drain, func(tx storage.Tx, _ *storage.MaintenanceWake, _ int64) error {
		_, err := a.finalizeIn(tx, executionID)
		return err
	})
}
