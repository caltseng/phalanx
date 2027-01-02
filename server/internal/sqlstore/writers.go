package sqlstore

import (
	"encoding/json"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

const writerColumns = `id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,
	replaced_id,attempt_id,session_id,session_url,confirmed_at,abandoned_at,state_reported_at,
	last_progress_at,progress_note,ended_at,end_reason,building_requested_at,building,capacity_revision`

func scanWriter(row scanner) (storage.WriterRecord, error) {
	var w storage.WriterRecord
	err := row.Scan(&w.ID, &w.ExecutionID, &w.ItemID, &w.CaptainID, &w.Runtime, &w.Nonce, &w.TokenDigest, &w.State, &w.CreatedAt,
		&w.ReplacedID, &w.AttemptID, &w.SessionID, &w.SessionURL, &w.ConfirmedAt, &w.AbandonedAt, &w.StateReportedAt,
		&w.LastProgressAt, &w.ProgressNote, &w.EndedAt, &w.EndReason, &w.BuildingRequestedAt, &w.Building, &w.CapacityRevision)
	return w, err
}

func (tx *Tx) WriterRecord(id string) (storage.WriterRecord, error) {
	return scanWriter(tx.conn.QueryRowContext(tx.ctx, "SELECT "+writerColumns+" FROM writers WHERE id=?", id))
}

func (tx *Tx) WriterIdentityExists(executionID, identity string) (bool, error) {
	var found bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM writers WHERE execution_id=?
		AND (id=? OR nonce=? OR session_id=? OR session_url=?))`,
		executionID, identity, identity, identity, identity).Scan(&found)
	return found, err
}

func (tx *Tx) WriterByNonce(nonce string) (*storage.WriterRecord, error) {
	row, err := scanWriter(tx.conn.QueryRowContext(tx.ctx, "SELECT "+writerColumns+" FROM writers WHERE nonce=?", nonce))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &row, err
}

func (tx *Tx) OpenWriterRecord(executionID string) (*storage.WriterRecord, error) {
	row, err := scanWriter(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+writerColumns+" FROM writers WHERE execution_id=? AND ended_at IS NULL", executionID))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &row, err
}

// LatestWriterRecord returns the execution's newest writer, open or ended.
func (tx *Tx) LatestWriterRecord(executionID string) (*storage.WriterRecord, error) {
	row, err := scanWriter(tx.conn.QueryRowContext(tx.ctx, "SELECT "+writerColumns+
		" FROM writers WHERE execution_id=? ORDER BY ended_at IS NULL DESC,created_at DESC,id DESC LIMIT 1", executionID))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &row, err
}

func (tx *Tx) InsertWriter(w storage.WriterRecord) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO writers
		(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,replaced_id,state,created_at,building,building_requested_at)
		VALUES (?,?,?,?,?,?,?,?,`+tx.text("launching")+`,?,?,?)`, w.ID, w.ExecutionID, w.ItemID, w.CaptainID, w.Runtime, w.Nonce,
		w.TokenDigest, w.ReplacedID, w.CreatedAt, w.Building, w.BuildingRequestedAt)
	return err
}

func (tx *Tx) RequestBuilding(writerID, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE writers SET building_requested_at=?,capacity_revision=capacity_revision+1 WHERE id=?", now, writerID)
	return err
}

func (tx *Tx) GrantBuilding(writerID string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE writers SET building=1,building_requested_at=NULL,capacity_revision=capacity_revision+1 WHERE id=?", writerID)
	return err
}

func (tx *Tx) RelinquishBuilding(writerID string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE writers SET building=0,building_requested_at=NULL,
		capacity_revision=capacity_revision+1 WHERE id=? AND (building=1 OR building_requested_at IS NOT NULL)`, writerID)
	return err
}

func (tx *Tx) SetHandoff(executionID string, head *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE executions SET handoff_head=? WHERE id=?", head, executionID)
	return err
}

func (tx *Tx) Handoff(executionID string) (*string, error) {
	var head *string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT handoff_head FROM executions WHERE id=?", executionID).Scan(&head)
	return head, err
}

func (tx *Tx) SetWriterAttempt(writerID string, attemptID *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE writers SET attempt_id=? WHERE id=?", attemptID, writerID)
	return err
}

func (tx *Tx) InsertAttempt(id, executionID, stage, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "INSERT INTO attempts(id,execution_id,stage,started_at) VALUES (?,?,?,?)",
		id, executionID, stage, now)
	return err
}

func (tx *Tx) EndAttempt(id, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE attempts SET ended_at=? WHERE id=?", now, id)
	return err
}

func (tx *Tx) OpenAttempt(executionID string) (*string, error) {
	var id string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT id FROM attempts WHERE execution_id=? AND ended_at IS NULL", executionID).Scan(&id)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &id, err
}

func (tx *Tx) AttemptActive(id string) (bool, error) {
	var active bool
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT EXISTS (SELECT 1 FROM attempts WHERE id=? AND ended_at IS NULL)", id).Scan(&active)
	return active, err
}

func (tx *Tx) CurrentAttemptStage(writerID, executionID, attemptID string) (string, error) {
	var stage string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT a.stage FROM attempts a JOIN writers w
		ON w.attempt_id=a.id AND w.execution_id=a.execution_id
		WHERE a.id=? AND a.execution_id=? AND a.ended_at IS NULL AND w.id=? AND w.ended_at IS NULL`,
		attemptID, executionID, writerID).Scan(&stage)
	return stage, err
}

func (tx *Tx) AttemptStage(id string) (string, error) {
	var stage string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT stage FROM attempts WHERE id=?", id).Scan(&stage)
	return stage, err
}

func (tx *Tx) Progress(writerID, now string, note *string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE writers SET last_progress_at=?,progress_note=coalesce(?,progress_note) WHERE id=?", now, note, writerID)
	return err
}

func (tx *Tx) EndWriter(writerID, now, reason string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE writers SET ended_at=?,end_reason=?,attempt_id=NULL WHERE id=?", now, reason, writerID)
	return err
}

func (tx *Tx) HistoryEventDetails(executionID string, version int64, event string) (*string, error) {
	var details string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT details_json FROM transition_history
		WHERE execution_id=? AND version=? AND event=?`, executionID, version, event).Scan(&details)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &details, err
}

func (tx *Tx) LatestUsage(writerID string) (*storage.LatestUsage, error) {
	var result storage.LatestUsage
	var snapshot, failure *string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT sequence,snapshot_json,failure_json FROM writer_usage WHERE writer_id=?",
		writerID).Scan(&result.Sequence, &snapshot, &failure)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	if snapshot != nil && *snapshot != "" {
		result.Snapshot = json.RawMessage(*snapshot)
	}
	if failure != nil && *failure != "" {
		result.AcquisitionError = json.RawMessage(*failure)
	}
	return &result, err
}

func (tx *Tx) DispatchSettings(now string) (storage.DispatchSettings, error) {
	var result storage.DispatchSettings
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT paused,max_writers,max_building_writers FROM dispatch_settings WHERE id=1").
		Scan(&result.Paused, &result.MaxWriters, &result.MaxBuildingWriters)
	if err != nil {
		return result, err
	}
	err = tx.conn.QueryRowContext(tx.ctx, `SELECT count(*),coalesce(sum(w.building),0) FROM writers w
		WHERE w.ended_at IS NULL AND EXISTS (SELECT 1 FROM executions e WHERE e.id=w.execution_id
		AND e.status NOT IN `+tx.terminalStatuses()+`)`).Scan(&result.ActiveWriters, &result.BuildingWriters)
	result.DeliveringWriters = result.ActiveWriters - result.BuildingWriters
	if err != nil {
		return result, err
	}
	result.PausedScopes, err = tx.DispatchPauses(now)
	if err != nil {
		return result, err
	}
	result.QuotaPausePercent, err = tx.QuotaPausePercent()
	if err != nil {
		return result, err
	}
	result.Quotas, err = tx.providerQuotas("", "", false)
	return result, err
}

func (tx *Tx) providerQuotas(runtime, account string, one bool) ([]storage.ProviderQuota, error) {
	query := "SELECT runtime,account,captain_id,observed_at,reported_at,snapshot_json,applied_pause FROM provider_quotas"
	var args []any
	if one {
		query += " WHERE runtime=? AND account=?"
		args = append(args, runtime, account)
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query+" ORDER BY runtime,account", args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ProviderQuota{}
	for rows.Next() {
		var row storage.ProviderQuota
		var snapshot string
		if err := rows.Scan(&row.Runtime, &row.Account, &row.CaptainID, &row.ObservedAt, &row.ReportedAt,
			&snapshot, &row.AppliedPause); err != nil {
			return nil, err
		}
		row.Snapshot = json.RawMessage(snapshot)
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ProviderQuota(runtime, account string) (*storage.ProviderQuota, error) {
	rows, err := tx.providerQuotas(runtime, account, true)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	return &rows[0], nil
}

func (tx *Tx) SaveProviderQuota(row storage.ProviderQuota) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO provider_quotas
		(runtime,account,captain_id,observed_at,reported_at,snapshot_json,applied_pause) VALUES (?,?,?,?,?,?,?)
		ON CONFLICT(runtime,account) DO UPDATE SET captain_id=excluded.captain_id, observed_at=excluded.observed_at,
		reported_at=excluded.reported_at, snapshot_json=excluded.snapshot_json, applied_pause=excluded.applied_pause`,
		row.Runtime, row.Account, row.CaptainID, row.ObservedAt, row.ReportedAt, string(row.Snapshot), row.AppliedPause)
	return err
}

func (tx *Tx) QuotaPausePercent() (*int64, error) {
	var percent int64
	switch err := tx.conn.QueryRowContext(tx.ctx, "SELECT pause_percent FROM quota_settings WHERE id=1").Scan(&percent); err {
	case nil:
		return &percent, nil
	case storage.ErrNotFound:
		return nil, nil
	default:
		return nil, err
	}
}

func (tx *Tx) SetQuotaPausePercent(percent *int64) error {
	if percent == nil {
		_, err := tx.conn.ExecContext(tx.ctx, "DELETE FROM quota_settings WHERE id=1")
		return err
	}
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO quota_settings (id,pause_percent) VALUES (1,?)
		ON CONFLICT(id) DO UPDATE SET pause_percent=excluded.pause_percent`, *percent)
	return err
}

func (tx *Tx) DispatchPauses(now string) ([]storage.DispatchPause, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT runtime,account,reason,paused_at,resume_at FROM dispatch_pauses
		WHERE resume_at IS NULL OR resume_at>? ORDER BY runtime,account`, now)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.DispatchPause{}
	for rows.Next() {
		var row storage.DispatchPause
		if err := rows.Scan(&row.Runtime, &row.Account, &row.Reason, &row.PausedAt, &row.ResumeAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

// PauseDispatchScope sets or replaces one scope's pause; a nil resumeAt lasts until resumed.
func (tx *Tx) PauseDispatchScope(runtime, account, reason, now string, resumeAt *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO dispatch_pauses (runtime,account,reason,paused_at,resume_at) VALUES (?,?,?,?,?)
		ON CONFLICT(runtime,account) DO UPDATE SET reason=excluded.reason,resume_at=excluded.resume_at`,
		runtime, account, reason, now, resumeAt)
	return err
}

func (tx *Tx) ResumeDispatchScope(runtime, account string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "DELETE FROM dispatch_pauses WHERE runtime=? AND account=?", runtime, account)
	return err
}

func (tx *Tx) BuildingReservations(nowMS int64, cutoff string, slots int64) ([]storage.BuildingReservation, error) {
	result := []storage.BuildingReservation{}
	if slots <= 0 {
		return result, nil
	}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT w.id,w.building_requested_at FROM writers w JOIN executions e ON e.id=w.execution_id
		WHERE w.ended_at IS NULL AND w.building=0 AND w.building_requested_at>?
		AND `+tx.json("e.state_json", "primary_pr")+` IS NOT NULL
		AND e.status IN (`+tx.text("queued")+`,`+tx.text("running")+`,`+tx.text("waiting_for_external")+`)
		AND `+tx.json("e.state_json", "stopping")+` IS NULL AND `+tx.json("e.state_json", "pending_output")+` IS NULL
		AND e.dependency_wait_json IS NULL AND (e.retry_at IS NULL OR e.retry_at<=?)
		AND (e.status!=`+tx.text("queued")+` OR e.ready_since<=?)
		ORDER BY w.building_requested_at,w.id LIMIT ?`, cutoff, nowMS, nowMS, slots)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		row := storage.BuildingReservation{Slots: 1}
		if err := rows.Scan(&row.WriterID, &row.RequestedAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ActiveWriters() ([]storage.WriterRecord, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT w.id,w.item_id,w.session_id,w.building FROM writers w
		WHERE w.ended_at IS NULL AND EXISTS (SELECT 1 FROM executions e WHERE e.id=w.execution_id
		AND e.status NOT IN `+tx.terminalStatuses()+`) ORDER BY w.created_at,w.id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.WriterRecord{}
	for rows.Next() {
		var row storage.WriterRecord
		if err := rows.Scan(&row.ID, &row.ItemID, &row.SessionID, &row.Building); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ConfirmWriter(writerID, owner, state, now string, sessionID, sessionURL *string, confirming, abandon, stateReported bool) error {
	var confirmedAt *string
	if confirming {
		confirmedAt = &now
	}
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE writers SET captain_id=?,session_id=coalesce(?,session_id),
		session_url=coalesce(?,session_url),confirmed_at=coalesce(confirmed_at,?),
		abandoned_at=CASE WHEN ?=1 THEN coalesce(abandoned_at,?) ELSE abandoned_at END,
		state=?,state_reported_at=CASE WHEN ?=1 THEN ? ELSE state_reported_at END WHERE id=?`,
		owner, sessionID, sessionURL, confirmedAt, abandon, now, state, stateReported, now, writerID)
	return err
}

func (tx *Tx) UpdateDispatch(paused *bool, maxWriters, maxBuilding *int64) error {
	columns := []string{}
	values := []any{}
	if paused != nil {
		columns, values = append(columns, "paused=?"), append(values, *paused)
	}
	if maxWriters != nil {
		columns, values = append(columns, "max_writers=?"), append(values, *maxWriters)
	}
	if maxBuilding != nil {
		columns, values = append(columns, "max_building_writers=?"), append(values, *maxBuilding)
	}
	if len(columns) == 0 {
		return nil
	}
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE dispatch_settings SET "+strings.Join(columns, ", ")+" WHERE id=1", values...)
	return err
}
