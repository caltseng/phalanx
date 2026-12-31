package application

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const refreshBatchSize = 32

func milestoneEvidence(state State) any {
	if state.Stopping != nil {
		return *state.Stopping
	}
	if state.PendingOutput != nil {
		return *state.PendingOutput
	}
	if state.Status == Failed || state.Status == Cancelled {
		return state.Status
	}
	if state.Status == Completed {
		return state.FinalOutput
	}
	if state.Stage == Delivery && state.ReadyRevision != nil && state.Candidate != nil &&
		state.ReadyRevision.Head == *state.Candidate && present(state.PrimaryPR) {
		return []any{state.PrimaryPR, state.ReadyRevision}
	}
	return nil
}

func refreshWait(tx storage.Tx, itemID, executionID string, nowMS int64) error {
	unmet, err := unmetDependencies(tx, itemID)
	if err != nil {
		return err
	}
	var wait *string
	if len(unmet) > 0 {
		data, err := json.Marshal(unmet)
		if err != nil {
			return err
		}
		text := string(data)
		wait = &text
	}
	return tx.UpdateDependencyWait(executionID, wait, nowMS)
}

func refreshItems(tx storage.Tx, items []string, nowMS int64) (*string, error) {
	limit := min(len(items), refreshBatchSize)
	for _, itemID := range items[:limit] {
		executionID, err := tx.QueuedExecution(itemID)
		if err == storage.ErrNotFound {
			continue
		}
		if err != nil {
			return nil, err
		}
		if err := refreshWait(tx, itemID, executionID, nowMS); err != nil {
			return nil, err
		}
	}
	if len(items) > refreshBatchSize {
		return &items[refreshBatchSize-1], nil
	}
	return nil, nil
}

func refreshDependents(tx storage.Tx, upstreamID, cursor string, now time.Time) error {
	items, err := tx.DependentItems(upstreamID, cursor, refreshBatchSize+1)
	if err != nil {
		return err
	}
	next, err := refreshItems(tx, items, now.UnixMilli())
	if err != nil {
		return err
	}
	return tx.ScheduleDependencyRefresh(upstreamID, next, now.UnixNano())
}

func auditBatch(tx storage.Tx, nowMS int64) error {
	cursor, err := tx.DependencyAuditCursor()
	if err != nil || cursor == nil {
		return err
	}
	items, err := tx.DependencyAuditItems(*cursor, refreshBatchSize+1)
	if err != nil {
		return err
	}
	next, err := refreshItems(tx, items, nowMS)
	if err != nil {
		return err
	}
	return tx.SetDependencyAuditCursor(next)
}

func (a *App) StartReconciliation(ctx context.Context) error {
	return a.Store.Write(ctx, func(tx storage.Tx) error {
		if err := backfillCancellations(tx); err != nil {
			return fmt.Errorf("backfill cancellation metadata: %w", err)
		}
		if err := tx.StartDependencyAudit(); err != nil {
			return err
		}
		return auditBatch(tx, a.Clock().UnixMilli())
	})
}

func (a *App) processUpstreamPage(ctx context.Context) error {
	return a.Store.Write(ctx, func(tx storage.Tx) error {
		upstreamID, cursor, err := tx.FirstDependencyJob()
		if err != nil || upstreamID == "" {
			return err
		}
		return refreshDependents(tx, upstreamID, cursor, a.Clock())
	})
}

func (a *App) processAuditPage(ctx context.Context) error {
	return a.Store.Write(ctx, func(tx storage.Tx) error { return auditBatch(tx, a.Clock().UnixMilli()) })
}

func (a *App) dependencyJobs(ctx context.Context) (bool, bool, error) {
	var jobs, audit bool
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		jobs, audit, err = tx.HasDependencyJobs()
		return err
	})
	return jobs, audit, err
}

func (a *App) ProcessRefresh(ctx context.Context) (bool, error) {
	jobs, audit, err := a.dependencyJobs(ctx)
	if err != nil {
		return false, err
	}
	if jobs {
		err = a.processUpstreamPage(ctx)
		if err != nil {
			return false, err
		}
	}
	if audit {
		err = a.processAuditPage(ctx)
		if err != nil {
			return false, err
		}
	}
	return jobs || audit, nil
}

func evidenceChanged(before, after State) (bool, error) {
	first, err := contract.Canonical(milestoneEvidence(before))
	if err != nil {
		return false, err
	}
	second, err := contract.Canonical(milestoneEvidence(after))
	return first != second, err
}
