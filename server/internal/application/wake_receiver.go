package application

import (
	"context"
	"errors"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// WakeDispatcher hands a reserved successor to the wake transport.
type WakeDispatcher interface {
	// CreateWake returns nil only once the transport confirms that it created
	// this exact wake. ALREADY_EXISTS, timeouts and transport errors are failures:
	// they may hide a deleted or never-created wake.
	CreateWake(ctx context.Context, creation WakeCreation) error
}

// ErrMaintenanceHandoff reports a required successor that was not confirmed.
var ErrMaintenanceHandoff = errors.New("maintenance successor handoff failed")

// PublishMaintenanceHint checks committed work and coalesces the next wake.
func (a *App) PublishMaintenanceHint(ctx context.Context, dispatcher WakeDispatcher) error {
	ctx = storage.WithBoundedCleanup(ctx)
	creation, err := a.ReserveMaintenanceWake(ctx)
	if err != nil || creation == nil {
		return err
	}
	return a.createMaintenanceWake(ctx, *creation, dispatcher)
}

// MaintenanceWake describes one transport-authenticated delivery. An empty
// Generation is the independent sweep; otherwise it is the delivered task name.
type MaintenanceWake struct {
	Generation string
	Startup    bool // reconcile startup work if a task turns out to be a no-op
	// Admission closes at shutdown: no new units start, but a claimed drain
	// still finishes and hands off within ctx.
	Admission            context.Context
	Reserve, UnitTimeout time.Duration
}

// ServeMaintenanceWake claims, drains and hands off one wake. It returns nil
// only when processing and any required handoff succeeded, or when the
// delivery is a stale or overlapping no-op. Any error is retryable by the
// transport: a failed drain is released and a failed create stays reserved.
func (a *App) ServeMaintenanceWake(ctx context.Context, wake MaintenanceWake, dispatcher WakeDispatcher) error {
	var drain *WakeDrain
	var creation *WakeCreation
	var err error
	if wake.Generation == "" {
		drain, creation, err = a.ClaimMaintenanceSweep(ctx)
	} else {
		drain, creation, err = a.ClaimMaintenanceTask(ctx, wake.Generation)
	}
	if err != nil {
		return err
	}
	if drain != nil {
		units, cancel := context.WithCancel(ctx)
		defer cancel()
		if wake.Admission != nil {
			defer context.AfterFunc(wake.Admission, cancel)()
			if wake.Admission.Err() != nil {
				cancel()
			}
		}
		err := a.RunMaintenanceDrain(units, *drain, wake.Reserve, wake.UnitTimeout)
		if err != nil && ctx.Err() == nil && wake.Admission != nil && wake.Admission.Err() != nil {
			// Shutdown interrupted a unit. Its transaction committed or not; the
			// finish rescans committed state and hands any remainder to a successor.
			err = nil
		}
		if err == nil {
			creation, err = a.FinishMaintenanceDrain(ctx, *drain)
		}
		if err != nil {
			// Hand the claim back so the transport's retry can drain again;
			// otherwise its expiry and the sweep recover it.
			release := a.ReleaseMaintenanceDrain(ctx, *drain)
			if errors.Is(release, ErrWakeDrainLost) {
				release = nil // Expired or finished; a newer claim may own the row.
			}
			return errors.Join(err, release)
		}
	}
	if creation == nil {
		if drain == nil && wake.Startup && wake.Generation != "" {
			return a.PublishMaintenanceHint(ctx, dispatcher)
		}
		return nil
	}
	return a.createMaintenanceWake(ctx, *creation, dispatcher)
}

func (a *App) createMaintenanceWake(ctx context.Context, creation WakeCreation, dispatcher WakeDispatcher) error {
	created := dispatcher.CreateWake(ctx, creation)
	complete := a.CompleteWakeCreation(ctx, creation, created == nil)
	if created != nil {
		return errors.Join(ErrMaintenanceHandoff, created, complete)
	}
	return complete
}
