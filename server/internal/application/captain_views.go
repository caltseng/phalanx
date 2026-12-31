package application

import (
	"context"
	"encoding/json"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type ReinforcementView struct {
	IntervalMinutes      int64   `json:"interval_minutes"`
	IntervalSeconds      float64 `json:"interval_seconds"`
	Interval             int64   `json:"interval"`
	AcknowledgedInterval int64   `json:"acknowledged_interval"`
	Due                  bool    `json:"due"`
}

func reinforcement(row storage.Captain, now time.Time) (ReinforcementView, error) {
	created, err := time.Parse(time.RFC3339Nano, row.CreatedAt)
	if err != nil {
		return ReinforcementView{}, err
	}
	interval := max(int64(0), (now.UnixMicro()-created.UnixMicro())/int64(captainReinforcementInterval/time.Microsecond))
	return ReinforcementView{IntervalMinutes: int64(captainReinforcementInterval / time.Minute),
		IntervalSeconds: captainReinforcementInterval.Seconds(), Interval: interval,
		AcknowledgedInterval: row.ReinforcedInterval, Due: row.State == "active" && interval > row.ReinforcedInterval}, nil
}

func captainView(tx storage.Tx, row storage.Captain, now time.Time) (any, error) {
	views, err := captainViews(tx, []storage.Captain{row}, now)
	if err != nil {
		return nil, err
	}
	return views[0], nil
}

func captainViews(tx storage.Tx, rows []storage.Captain, now time.Time) ([]CaptainView, error) {
	snapshot, err := captainViewSnapshot(tx, rows, true)
	if err != nil {
		return nil, err
	}
	return snapshot.views(now)
}

type captainProjection struct {
	rows        []storage.Captain
	inventories []storage.CaptainInventory
	details     map[string]storage.CaptainDetails
	backfill    map[string][]storage.UsageBackfillRow
}

// captainViewSnapshot skips the ended-writer window and usage backfill reads for summaries.
func captainViewSnapshot(tx storage.Tx, rows []storage.Captain, full bool) (captainProjection, error) {
	snapshot := captainProjection{rows: rows}
	var err error
	snapshot.inventories, err = tx.CaptainInventories()
	if err != nil {
		return snapshot, err
	}
	ids := make([]string, 0, len(rows))
	for _, row := range rows {
		ids = append(ids, row.ID)
	}
	snapshot.details, err = tx.CaptainDetailsBatch(ids, full)
	if err != nil || !full {
		return snapshot, err
	}
	snapshot.backfill, err = tx.CaptainUsageBackfill(ids, usageBackfillFilter())
	return snapshot, err
}

func (snapshot captainProjection) views(now time.Time) ([]CaptainView, error) {
	reports, err := sessionReports(snapshot.inventories)
	if err != nil {
		return nil, err
	}
	views := make([]CaptainView, 0, len(snapshot.rows))
	for _, row := range snapshot.rows {
		isLive := false
		if row.State != "ended" {
			gone, err := captainGone(row)
			if err != nil {
				return nil, err
			}
			isLive = now.Before(gone)
		}
		view, err := captainViewWithContext(row, now, isLive, reports, snapshot.details[row.ID])
		if err != nil {
			return nil, err
		}
		view.UsageBackfill = usageBackfillViews(snapshot.backfill[row.ID])
		views = append(views, view)
	}
	return views, nil
}

func (snapshot captainProjection) summaries(now time.Time) ([]CaptainSummary, error) {
	views, err := snapshot.views(now)
	if err != nil {
		return nil, err
	}
	summaries := make([]CaptainSummary, 0, len(views))
	for _, view := range views {
		summaries = append(summaries, view.CaptainSummary)
	}
	return summaries, nil
}

func sessionReportsSnapshot(tx storage.Tx) (map[sessionKey]string, error) {
	inventories, err := tx.CaptainInventories()
	if err != nil {
		return nil, err
	}
	return sessionReports(inventories)
}

func sessionReports(inventories []storage.CaptainInventory) (map[sessionKey]string, error) {
	reports := map[sessionKey]string{}
	for _, inventory := range inventories {
		sessions, err := storedSessions(inventory.SessionsJSON)
		if err != nil {
			return nil, err
		}
		for _, report := range sessions {
			availability := textValue(report.Availability)
			if availability != "present" && availability != "missing" && availability != "deleted" {
				continue
			}
			runtime := ""
			if present(report.Runtime) {
				runtime = *report.Runtime
			} else {
				runtime = recordedSessionKey(inventory.Session, "").runtime
			}
			reports[recordedSessionKey(report.ID, runtime)] = availability
		}
	}
	return reports, nil
}

// CaptainSummary is the recurring list projection. Full views add inventories, pickup,
// the ended-writer window and usage backfill, which callers read per Captain on demand.
type CaptainSummary struct {
	ID                  string                  `json:"id"`
	SessionRef          string                  `json:"session_ref"`
	CharterRevision     string                  `json:"charter_revision"`
	Runtime             string                  `json:"runtime,omitempty"`
	MachineName         *string                 `json:"machine_name,omitempty"`
	SessionAvailability string                  `json:"session_availability"`
	SessionLink         SessionLink             `json:"session_link"`
	ParentID            *string                 `json:"parent_id"`
	State               string                  `json:"state"`
	WakeCount           int64                   `json:"wake_count"`
	CompactionCount     *int64                  `json:"compaction_count"`
	Reinforcement       ReinforcementView       `json:"reinforcement"`
	Focus               json.RawMessage         `json:"focus"`
	HandoffNote         *string                 `json:"handoff_note"`
	CreatedAt           string                  `json:"created_at"`
	HeartbeatAt         string                  `json:"heartbeat_at"`
	WakeAt              string                  `json:"wake_at,omitempty"`
	EndingAt            *string                 `json:"ending_at"`
	NextWakeSeconds     *int64                  `json:"next_wake_seconds"`
	MaxWakeSeconds      int64                   `json:"max_wake_seconds"`
	StaleAt             string                  `json:"stale_at"`
	Live                bool                    `json:"live"`
	Stale               bool                    `json:"stale"`
	OpenIntents         []storage.CaptainIntent `json:"open_intents"`
	Successors          []string                `json:"successors"`
	CleanupPending      int64                   `json:"cleanup_pending"`
	SuccessorName       string                  `json:"successor_name"`
}

type CaptainView struct {
	CaptainSummary
	Pickup        json.RawMessage              `json:"pickup"`
	Sessions      json.RawMessage              `json:"sessions"`
	EndedWriters  []storage.EndedCaptainWriter `json:"ended_writers"`
	UsageBackfill []UsageBackfillView          `json:"usage_backfill"`
}

func captainViewWithContext(row storage.Captain, now time.Time, live bool, reports map[sessionKey]string, details storage.CaptainDetails) (CaptainView, error) {
	pickup, err := captainPickup(row)
	if err != nil {
		return CaptainView{}, err
	}
	observed := reports[recordedSessionKey(row.SessionRef, "")]
	if observed == "" {
		observed = "unverified"
	}
	reinforced, err := reinforcement(row, now)
	if err != nil {
		return CaptainView{}, err
	}
	short := row.ID
	if len(short) > 8 {
		short = short[:8]
	}
	gone, err := captainGone(row)
	if err != nil {
		return CaptainView{}, err
	}
	schedule, err := storedCaptainSchedule(row)
	if err != nil {
		return CaptainView{}, err
	}
	var wakeAt string
	if row.WakeWatermarkJSON != nil {
		if err := json.Unmarshal([]byte(*row.WakeWatermarkJSON), &wakeAt); err != nil {
			return CaptainView{}, err
		}
	}
	return CaptainView{CaptainSummary: CaptainSummary{
		ID: row.ID, SessionRef: row.SessionRef, CharterRevision: row.CharterRevision,
		Runtime: pickup.runtime, MachineName: pickup.MachineName,
		SessionAvailability: observed, SessionLink: sessionTarget(row.SessionRef, "", "", observed, false),
		ParentID: row.ParentID, State: row.State, WakeCount: row.WakeCount, CompactionCount: row.CompactionCount,
		Reinforcement: reinforced, Focus: json.RawMessage(row.FocusJSON), HandoffNote: row.HandoffNote,
		CreatedAt: row.CreatedAt, HeartbeatAt: row.HeartbeatAt, EndingAt: row.EndingAt,
		WakeAt: wakeAt, NextWakeSeconds: schedule, MaxWakeSeconds: contract.MaxCaptainWakeSeconds, StaleAt: timestamp(gone),
		Live: live, Stale: row.State != "ended" && !live,
		OpenIntents: details.OpenIntents, Successors: details.Successors, CleanupPending: details.CleanupPending,
		SuccessorName: "phx captain " + short,
	}, Pickup: json.RawMessage(row.PickupJSON), Sessions: json.RawMessage(row.SessionsJSON), EndedWriters: details.EndedWriters}, nil
}

func (a *App) Captain(ctx context.Context, id string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		row, err := captainRow(tx, id)
		if err != nil {
			return err
		}
		result, err = captainView(tx, row, a.Clock().UTC())
		return err
	})
	return result, err
}

func (a *App) Captains(ctx context.Context, limit int) (any, error) {
	response, err := a.CaptainList(ctx, limit, false, ConditionalRead{})
	return response.Body, err
}

// CaptainList returns full views, or summaries for recurring reads. Its validator digests the
// encoded body, so heartbeats, liveness deadlines and other time-only transitions change it.
func (a *App) CaptainList(ctx context.Context, limit int, summary bool, condition ConditionalRead) (OperatorResponse, error) {
	var snapshot captainProjection
	var now time.Time
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		rows, err := tx.Captains(limit)
		if err != nil {
			return err
		}
		now = a.Clock().UTC()
		snapshot, err = captainViewSnapshot(tx, rows, !summary)
		return err
	})
	if err != nil {
		return OperatorResponse{}, err
	}
	var captains any
	if summary {
		captains, err = snapshot.summaries(now)
	} else {
		captains, err = snapshot.views(now)
	}
	if err != nil {
		return OperatorResponse{}, err
	}
	encoded, err := encodeResponse(map[string]any{"captains": captains})
	if err != nil {
		return OperatorResponse{}, err
	}
	tag := `W/"` + contract.Digest(string(encoded.JSON)) + `"`
	expected := strings.TrimPrefix(tag, "W/")
	for _, value := range strings.Split(condition.IfNoneMatch, ",") {
		if value = strings.TrimPrefix(strings.TrimSpace(value), "W/"); value == expected || value == "*" {
			return OperatorResponse{ETag: tag, NotModified: true}, nil
		}
	}
	return OperatorResponse{Body: encoded, ETag: tag}, nil
}
