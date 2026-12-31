package storage

import (
	"context"
	"sync/atomic"
)

type maintenanceHintKey struct{}

// CollectMaintenanceHint scopes durable-work notifications to the outer request.
func CollectMaintenanceHint(ctx context.Context) (context.Context, *atomic.Bool) {
	hint := new(atomic.Bool)
	return context.WithValue(ctx, maintenanceHintKey{}, hint), hint
}

// HintMaintenance marks a possible write; the caller rescans after transactions
// finish, so even a write subsequently rolled back is safe to mark.
func HintMaintenance(ctx context.Context) {
	if hint, ok := ctx.Value(maintenanceHintKey{}).(*atomic.Bool); ok {
		hint.Store(true)
	}
}
