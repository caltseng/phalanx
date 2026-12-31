package application

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// RunMaintenancePass processes at most one page of each refresh class and one
// report batch. On success it returns the next wake time (nil if no work remains).
// The caller owns transport and handoff and must supply its overall deadline.
func (a *App) RunMaintenancePass(ctx context.Context, reserve, unitTimeout time.Duration) (*time.Time, error) {
	deadline, ok := ctx.Deadline()
	if !ok || reserve <= 0 || unitTimeout <= 0 {
		return nil, errors.New("maintenance requires a deadline and positive handoff and unit budgets")
	}
	scanDeadline := deadline.Add(-reserve)
	workDeadline := scanDeadline.Add(-unitTimeout)
	var failures []error
	run := func(name string, fn func(context.Context) error) bool {
		unitDeadline := time.Now().Add(unitTimeout)
		if ctx.Err() != nil || unitDeadline.After(workDeadline) {
			return false
		}
		unit, cancel := context.WithDeadline(ctx, unitDeadline)
		defer cancel()
		if err := fn(unit); err != nil {
			failures = append(failures, fmt.Errorf("%s: %w", name, err))
		}
		return true
	}

	// Give each refresh class a turn before a continuously full report batch.
	// Avoid taking the write lock for empty queues; still try both on a read error.
	var jobs, audit bool
	run("select dependency refresh work", func(unit context.Context) error {
		var err error
		jobs, audit, err = a.dependencyJobs(unit)
		if err != nil {
			jobs, audit = true, true
		}
		return err
	})
	if jobs {
		run("upstream refresh", a.processUpstreamPage)
	}
	if audit {
		run("dependency audit", a.processAuditPage)
	}
	var due []string
	run("select due reports", func(unit context.Context) error {
		var err error
		due, err = a.dueFinalizations(unit)
		return err
	})
	for _, id := range due {
		if !run("finalize report "+id, func(unit context.Context) error {
			_, err := a.FinalizeAttempt(unit, id)
			return err
		}) {
			break
		}
	}

	// Scan even after a failed or empty pass. Transport owns retry on error.
	scan, cancel := context.WithDeadline(ctx, scanDeadline)
	defer cancel()
	var next *time.Time
	err := a.Store.Read(scan, func(tx storage.Tx) error {
		dueAt, err := tx.NextMaintenanceDue()
		if err != nil {
			return err
		}
		if dueAt != nil {
			wake := time.Unix(*dueAt, 0)
			now := a.Clock()
			if wake.Before(now) {
				wake = now
			}
			next = &wake
		}
		return nil
	})
	if err != nil {
		failures = append(failures, fmt.Errorf("scan remaining maintenance work: %w", err))
	}
	if len(failures) != 0 {
		return nil, errors.Join(failures...)
	}
	return next, nil
}
