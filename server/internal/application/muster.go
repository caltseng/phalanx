package application

import (
	"context"
	"github.com/caltseng/phalanx/server/internal/storage"
	"sort"
	"time"
)

func (a *App) MusterStatus(ctx context.Context, home *string) (any, error) {
	var result any
	now := a.Clock().UTC()
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		_, live, err := liveSnapshot(tx, now)
		if err != nil {
			return err
		}
		ids := make([]string, 0, len(live))
		for id := range live {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		captains := []map[string]any{}
		for _, id := range ids {
			row := live[id]
			captains = append(captains, map[string]any{"id": row.ID, "session_ref": row.SessionRef,
				"state": row.State, "heartbeat_at": row.HeartbeatAt})
		}
		writers, err := tx.MusterWriters()
		if err != nil {
			return err
		}
		rows, err := tx.ReconcilerHeartbeats()
		if err != nil {
			return err
		}
		reconcilers := []map[string]any{}
		for _, row := range rows {
			stamp, err := time.Parse(time.RFC3339Nano, row.LastSeen)
			if err != nil {
				return err
			}
			seconds := elapsedSeconds(now, stamp)
			var age any = seconds
			if seconds <= 0 {
				age = int64(0)
			}
			reconcilers = append(reconcilers, map[string]any{"runner_id": row.RunnerID, "last_seen": row.LastSeen,
				"age_seconds": age, "stale": seconds >= observationStaleDelay.Seconds()})
		}
		settings, err := tx.DispatchSettings(timestamp(now))
		if err != nil {
			return err
		}
		result = map[string]any{"status": "ok", "identity": map[string]any{"home": home},
			"captains": captains, "writers": writers, "reconcilers": reconcilers,
			"dispatch_paused": settings.Paused, "dispatch_paused_scopes": settings.PausedScopes,
			"dispatch_quotas": withQuotaFreshness(settings, now).Quotas, "quota_pause_percent": settings.QuotaPausePercent,
			"observed_at": automaticISO(now)}
		return nil
	})
	return result, err
}
