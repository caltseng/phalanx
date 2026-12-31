package storage

import (
	"context"
	"sync/atomic"
)

type maintenanceHintKey struct{}
type boundedCleanupKey struct{}

// WithBoundedCleanup keeps transaction cleanup within the caller's budget.
func WithBoundedCleanup(ctx context.Context) context.Context {
	return context.WithValue(ctx, boundedCleanupKey{}, true)
}

func BoundedCleanup(ctx context.Context) bool {
	return ctx.Value(boundedCleanupKey{}) == true
}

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
