package application

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

// CaptainQuota records an active Captain's provider quota observation for its own
// runtime and account scope. When the owner set a quota threshold, a fresh observed
// bucket at or below it applies that scope's dispatch pause. A later fresh observation
// with every limited bucket above it, or any fresh observation once the threshold is off,
// lifts only a pause quota monitoring applied. Unavailable, stale or incomplete
// observations never resume, and only fresh observed buckets pause: a failed or
// missing acquisition is not exhaustion.
func (a *App) CaptainQuota(ctx context.Context, id string, snapshot contract.QuotaSnapshot) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := captainRow(tx, id)
		if err != nil {
			return err
		}
		if row.State != "active" {
			return &Conflict{"Only an active Captain reports provider quota"}
		}
		runtime, account, err := captainDispatchScope(row)
		if err != nil {
			return err
		}
		if runtime == "" {
			return &Conflict{"Captain has no runtime dispatch scope; set runtime in its shift config and heartbeat"}
		}
		observedAt := timestamp(snapshot.ObservedAt.Time)
		previous, err := tx.ProviderQuota(runtime, account)
		if err != nil {
			return err
		}
		if previous != nil && observedAt < previous.ObservedAt {
			return &Conflict{"A newer quota observation is already recorded for this scope"}
		}
		now := timestamp(a.Clock())
		settings, err := tx.DispatchSettings(now)
		if err != nil {
			return err
		}
		var applied *string
		if previous != nil {
			applied = previous.AppliedPause
		}
		exact := exactPause(settings.PausedScopes, runtime, account)
		owned := applied != nil && exact != nil && exact.Reason == *applied
		if !owned {
			applied = nil
		}
		// Only a fresh observation acts; stale or incomplete data neither pauses nor resumes.
		fresh := a.Clock().Sub(snapshot.ObservedAt.Time) < quotaStaleAfter
		if snapshot.Status == "observed" && fresh {
			lowest, bucket, complete := snapshot.MinimumRemaining()
			threshold := settings.QuotaPausePercent
			switch {
			case threshold != nil && lowest != nil && *lowest <= float64(*threshold) &&
				pausedScope(settings.PausedScopes, runtime, account) == nil:
				reason := fmt.Sprintf("Quota: %s has %s%% remaining, at or below the owner threshold of %d%% (observed %s)",
					bucket.ID, strconv.FormatFloat(*lowest, 'f', -1, 64), *threshold, observedAt)
				if err := tx.PauseDispatchScope(runtime, account, reason, now, nil); err != nil {
					return err
				}
				applied = &reason
			case owned && (threshold == nil || (complete && lowest != nil && *lowest > float64(*threshold))):
				if err := tx.ResumeDispatchScope(runtime, account); err != nil {
					return err
				}
				applied = nil
			}
		}
		body, err := contract.Canonical(snapshot)
		if err != nil {
			return err
		}
		saved := storage.ProviderQuota{Runtime: runtime, Account: account, CaptainID: id, ObservedAt: observedAt,
			ReportedAt: now, Snapshot: []byte(body), AppliedPause: applied}
		if err := tx.SaveProviderQuota(saved); err != nil {
			return err
		}
		result = withQuotaFreshness(storage.DispatchSettings{Quotas: []storage.ProviderQuota{saved}}, a.Clock()).Quotas[0]
		return nil
	})
	return result, err
}

func exactPause(pauses []storage.DispatchPause, runtime, account string) *storage.DispatchPause {
	for i := range pauses {
		if pauses[i].Runtime == runtime && pauses[i].Account == account {
			return &pauses[i]
		}
	}
	return nil
}

// quotaStaleAfter marks an observation stale for display; staleness never pauses or resumes.
const quotaStaleAfter = time.Hour

// withQuotaFreshness fills each quota observation's read-time age and staleness.
func withQuotaFreshness(settings storage.DispatchSettings, now time.Time) storage.DispatchSettings {
	for i := range settings.Quotas {
		quota := &settings.Quotas[i]
		observed, err := time.Parse(time.RFC3339Nano, quota.ObservedAt)
		if err != nil {
			continue
		}
		age := max(0, int64(now.Sub(observed)/time.Second))
		quota.AgeSeconds, quota.Stale = &age, now.Sub(observed) >= quotaStaleAfter
	}
	return settings
}
