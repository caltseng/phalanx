package application

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// maintenanceUnits lets the local pass and the fenced wake drain share one
// bounded schedule while each unit keeps its own transaction and checks.
type maintenanceUnits struct {
	dependencyJobs  func(context.Context) (bool, bool, error)
	upstream, audit func(context.Context) error
	finalize        func(context.Context, string) error
}

func maintenanceBudget(ctx context.Context, reserve, unitTimeout time.Duration) (time.Time, time.Duration, error) {
	deadline, ok := ctx.Deadline()
	if !ok || reserve <= 0 || unitTimeout <= 0 {
		return time.Time{}, 0, errors.New("maintenance requires a deadline and positive handoff and unit budgets")
	}
	scanDeadline := deadline.Add(-reserve)
	// Under a tight deadline, leave a slot for each selection, both refresh
	// pages, the first report, and the final scan, even if an earlier unit stalls.
	budget := min(unitTimeout, time.Until(scanDeadline)/6)
	if budget <= 0 {
		return time.Time{}, 0, fmt.Errorf("maintenance handoff window reached: %w", context.DeadlineExceeded)
	}
	return scanDeadline, budget, nil
}

// runMaintenanceUnits processes at most one page of each refresh class and one
// report batch, stopping before a unit could run into the scan window.
func (a *App) runMaintenanceUnits(ctx context.Context, scanDeadline time.Time, budget time.Duration, units maintenanceUnits) []error {
	workDeadline := scanDeadline.Add(-budget)
	var failures []error
	run := func(name string, fn func(context.Context) error) bool {
		unitDeadline := time.Now().Add(budget)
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
		jobs, audit, err = units.dependencyJobs(unit)
		if err != nil {
			jobs, audit = true, true
		}
		return err
	})
	if jobs {
		run("upstream refresh", units.upstream)
	}
	if audit {
		run("dependency audit", units.audit)
	}
	var due []string
	run("select due reports", func(unit context.Context) error {
		var err error
		due, err = a.DueMaintenanceFinalizations(unit)
		return err
	})
	for _, id := range due {
		if !run("finalize report "+id, func(unit context.Context) error { return units.finalize(unit, id) }) {
			break
		}
	}
	return failures
}

// RunMaintenancePass processes at most one page of each refresh class and one
// report batch. On success it returns the next wake time (nil if no work remains).
// The caller owns transport and handoff and must supply its overall deadline.
func (a *App) RunMaintenancePass(ctx context.Context, reserve, unitTimeout time.Duration) (*time.Time, error) {
	scanDeadline, budget, err := maintenanceBudget(ctx, reserve, unitTimeout)
	if err != nil {
		return nil, err
	}
	type uncertainReport struct {
		id  string
		err error
	}
	var uncertain []uncertainReport
	failures := a.runMaintenanceUnits(ctx, scanDeadline, budget, maintenanceUnits{
		dependencyJobs: a.dependencyJobs, upstream: a.processUpstreamPage, audit: a.processAuditPage,
		finalize: func(unit context.Context, id string) error {
			_, err := a.FinalizeAttempt(unit, id)
			var unknown *storage.UnknownCommit
			if errors.Is(err, context.DeadlineExceeded) && errors.As(err, &unknown) {
				uncertain = append(uncertain, uncertainReport{id, fmt.Errorf("finalize report %s: %w", id, err)})
				return nil
			}
			return err
		},
	})

	// Scan even after a failed or empty pass. Transport owns retry on error.
	scan, cancel := context.WithDeadline(ctx, scanDeadline)
	defer cancel()
	var next *time.Time
	var stillDue []error
	err = a.Store.Read(scan, func(tx storage.Tx) error {
		now := a.Clock()
		// An expired COMMIT acknowledgement is not proof of rollback. Check
		// committed work in the existing scan window, without replaying it.
		for _, report := range uncertain {
			_, err := tx.DueFinalization(report.id, now.Unix())
			switch {
			case err == nil:
				stillDue = append(stillDue, report.err)
			case err != storage.ErrNotFound:
				return fmt.Errorf("reconcile report %s: %w", report.id, err)
			}
		}
		dueAt, err := tx.NextMaintenanceDue()
		if err != nil {
			return err
		}
		if dueAt != nil {
			wake := time.Unix(*dueAt, 0)
			if wake.Before(now) {
				wake = now
			}
			next = &wake
		}
		return nil
	})
	// Store cleanup can finish after the transaction's context expires.
	if err == nil {
		err = scan.Err()
		if err == nil && !time.Now().Before(scanDeadline) {
			err = context.DeadlineExceeded
		}
	}
	if err != nil {
		for _, report := range uncertain {
			failures = append(failures, report.err)
		}
		failures = append(failures, fmt.Errorf("scan remaining maintenance work: %w", err))
	} else {
		failures = append(failures, stillDue...)
	}
	if len(failures) != 0 {
		return nil, errors.Join(failures...)
	}
	return next, nil
}

// RunMaintenanceDrain is the fenced counterpart of RunMaintenancePass for a
// claimed wake. Every write rechecks the drain fence; the caller finishes the
// drain, which rescans and reserves any successor in the reserved window.
func (a *App) RunMaintenanceDrain(ctx context.Context, drain WakeDrain, reserve, unitTimeout time.Duration) error {
	scanDeadline, budget, err := maintenanceBudget(ctx, reserve, unitTimeout)
	if err != nil {
		return err
	}
	failures := a.runMaintenanceUnits(ctx, scanDeadline, budget, maintenanceUnits{
		dependencyJobs: func(unit context.Context) (jobs, audit bool, err error) {
			err = a.Store.Read(unit, func(tx storage.Tx) error {
				var err error
				if jobs, audit, err = tx.HasDependencyJobs(); err != nil {
					return err
				}
				// A queued rollout epoch starts its audit inside the fenced page.
				wake, err := tx.MaintenanceWake()
				audit = audit || len(wake.PendingEpochs) != 0
				return err
			})
			return jobs, audit, err
		},
		upstream: func(unit context.Context) error { return a.ProcessMaintenanceDependencyJob(unit, drain) },
		audit:    func(unit context.Context) error { return a.ProcessMaintenanceAudit(unit, drain) },
		finalize: func(unit context.Context, id string) error { return a.ProcessMaintenanceFinalization(unit, drain, id) },
	})
	return errors.Join(failures...)
}
