package postgres

import (
	"github.com/caltseng/phalanx/server/internal/storage"
)

func scanFlag(row scanner) (storage.FlagRecord, error) {
	var result storage.FlagRecord
	err := row.Scan(&result.Kind, &result.ItemID, &result.ExecutionID, &result.CaptainID, &result.Reason,
		&result.Recovery, &result.NotifyOwner, &result.FirstSeen, &result.UpdatedAt)
	return result, err
}

const flagColumns = "kind,item_id,execution_id,captain_id,reason,recovery,notify_owner,first_seen,updated_at"

func (tx *Tx) StoredFlags(executionID string) (value0 []storage.FlagRecord, storageErr error) {
	defer translateError(&storageErr)

	query, parameters := "SELECT "+flagColumns+" FROM flags", []any{}
	if executionID != "" {
		query += " WHERE execution_id=?"
		parameters = append(parameters, executionID)
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query, parameters...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.FlagRecord{}
	for rows.Next() {
		row, err := scanFlag(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) RaiseFlag(row storage.FlagRecord) (value0 storage.FlagRecord, storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO flags (kind,item_id,execution_id,captain_id,reason,recovery,notify_owner,first_seen,updated_at) VALUES (?,?,?,?,?,?,?,?,?)
		ON CONFLICT(kind,item_id,execution_id,captain_id) DO UPDATE SET reason=excluded.reason,recovery=excluded.recovery,
		notify_owner=excluded.notify_owner,updated_at=excluded.updated_at`, row.Kind, row.ItemID, row.ExecutionID,
		row.CaptainID, row.Reason, row.Recovery, row.NotifyOwner, row.FirstSeen, row.UpdatedAt)
	if err != nil {
		return row, err
	}
	return scanFlag(tx.conn.QueryRowContext(tx.ctx, "SELECT "+flagColumns+
		" FROM flags WHERE kind=? AND item_id=? AND execution_id=? AND captain_id=?",
		row.Kind, row.ItemID, row.ExecutionID, row.CaptainID))
}

func (tx *Tx) ClearFlag(kind, itemID, executionID, captainID string) (value0 bool, storageErr error) {
	defer translateError(&storageErr)

	result, err := tx.conn.ExecContext(tx.ctx, "DELETE FROM flags WHERE kind=? AND item_id=? AND execution_id=? AND captain_id=?",
		kind, itemID, executionID, captainID)
	if err != nil {
		return false, err
	}
	count, err := result.RowsAffected()
	return count > 0, err
}

func (tx *Tx) FlagWriters(executionID string) (value0 []storage.FlagWriter, storageErr error) {
	defer translateError(&storageErr)

	query := `SELECT w.id,w.execution_id,w.item_id,w.captain_id,w.runtime,w.nonce,w.state,w.session_id,w.created_at,
		w.confirmed_at,w.state_reported_at,w.last_progress_at,w.progress_note,w.building,w.building_requested_at,p.last_advanced_at
		FROM writers w JOIN executions e ON e.id=w.execution_id JOIN operator_progress p ON p.execution_id=w.execution_id
		WHERE w.ended_at IS NULL AND e.status NOT IN ` + terminalStatusesSQL
	parameters := []any{}
	if executionID != "" {
		query += " AND e.id=?"
		parameters = append(parameters, executionID)
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query+" ORDER BY w.created_at,w.id", parameters...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.FlagWriter{}
	for rows.Next() {
		var row storage.FlagWriter
		if err := rows.Scan(&row.ID, &row.ExecutionID, &row.ItemID, &row.CaptainID, &row.Runtime, &row.Nonce,
			&row.State, &row.SessionID, &row.CreatedAt, &row.ConfirmedAt, &row.StateReportedAt, &row.LastProgressAt,
			&row.ProgressNote, &row.Building, &row.BuildingRequestedAt, &row.LastAdvancedAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) OverdueQueue(cutoffMS int64) (value0 []storage.QueueProjection, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT e.id,e.item_id,e.queue_repository,e.stage,e.state_json,
		e.ready_since,e.retry_at,e.dependency_wait_json FROM executions e WHERE e.status=bytes('queued')
		AND e.ready_since<=? AND e.dependency_wait_json IS NULL
		AND NOT EXISTS(SELECT 1 FROM writers WHERE execution_id=e.id AND ended_at IS NULL)
		ORDER BY e.ready_since,e.id`, cutoffMS)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.QueueProjection{}
	for rows.Next() {
		var row storage.QueueProjection
		if err := rows.Scan(&row.ID, &row.ItemID, &row.RepositoryID, &row.Stage, &row.StateJSON,
			&row.ReadySince, &row.RetryAt, &row.DependencyWait); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ActiveCaptainHolds(cutoff string) (value0 []storage.CaptainHold, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT action.execution_id,action.captain_id,action.reason
		FROM captain_actions AS action JOIN executions AS execution ON execution.id=action.execution_id
		WHERE action.action=bytes('held') AND action.created_at>? AND execution.status=bytes('queued') AND action.version=execution.version
		AND NOT EXISTS(SELECT 1 FROM captain_actions AS latest
			WHERE latest.execution_id=action.execution_id AND latest.version=action.version
			AND (latest.created_at,latest.insertion_order)>(action.created_at,action.insertion_order))`, cutoff)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.CaptainHold{}
	for rows.Next() {
		var row storage.CaptainHold
		if err := rows.Scan(&row.ExecutionID, &row.CaptainID, &row.Reason); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) OldestOpenWork() (value0 *string, storageErr error) {
	defer translateError(&storageErr)

	var stamp *string
	err := tx.conn.QueryRowContext(tx.ctx,
		`SELECT decode(min(encode(created_at,'hex') COLLATE "C"),'hex') FROM executions WHERE status NOT IN `+terminalStatusesSQL).Scan(&stamp)
	return stamp, err
}

func (tx *Tx) RegisteredSessionReferences() (value0 []string, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT session_id FROM writers WHERE ended_at IS NULL AND session_id IS NOT NULL
		UNION SELECT session_ref FROM captains WHERE state!=bytes('ended') ORDER BY 1`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []string{}
	for rows.Next() {
		var value string
		if err := rows.Scan(&value); err != nil {
			return nil, err
		}
		result = append(result, value)
	}
	return result, rows.Err()
}

func (tx *Tx) AllArchivedSessions() (value0 map[string]bool, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT session_id FROM session_archives")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string]bool{}
	for rows.Next() {
		var value string
		if err := rows.Scan(&value); err != nil {
			return nil, err
		}
		result[value] = true
	}
	return result, rows.Err()
}

func (tx *Tx) UnresolvedArchives(limit int) (value0 []storage.UnresolvedArchive, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx,
		"SELECT session_id,outcome,reason,updated_at FROM session_archives WHERE outcome!=bytes('archived') ORDER BY updated_at LIMIT ?", limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.UnresolvedArchive{}
	for rows.Next() {
		var row storage.UnresolvedArchive
		if err := rows.Scan(&row.SessionID, &row.Outcome, &row.Reason, &row.UpdatedAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ActiveOverdue(cutoff, executionID string, limit int) (value0 []storage.ActiveWorkProjection, storageErr error) {
	defer translateError(&storageErr)

	query := `SELECT e.id,e.item_id,e.stage,e.status,e.state_json,
		(SELECT decode(min(encode(started_at,'hex') COLLATE "C"),'hex') FROM attempts WHERE execution_id=e.id) AS started_at,
		w.id,w.captain_id,w.session_id,w.last_progress_at,w.progress_note,
		a.captain_id,a.action,a.created_at,a.reason
		FROM executions e LEFT JOIN writers w ON w.execution_id=e.id AND w.ended_at IS NULL
		LEFT JOIN captain_actions a ON a.insertion_order=(SELECT latest.insertion_order FROM captain_actions latest
			WHERE latest.execution_id=e.id ORDER BY latest.created_at DESC,latest.insertion_order DESC LIMIT 1)
		WHERE e.status NOT IN ` + terminalStatusesSQL + ` AND (SELECT decode(min(encode(a.started_at,'hex') COLLATE "C"),'hex') FROM attempts a WHERE a.execution_id=e.id)<?`
	parameters := []any{cutoff}
	if executionID != "" {
		query += " AND e.id=?"
		parameters = append(parameters, executionID)
	}
	parameters = append(parameters, limit)
	rows, err := tx.conn.QueryContext(tx.ctx, query+" ORDER BY started_at,e.id LIMIT ?", parameters...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ActiveWorkProjection{}
	for rows.Next() {
		var row storage.ActiveWorkProjection
		if err := rows.Scan(&row.ID, &row.ItemID, &row.Stage, &row.Status, &row.StateJSON, &row.StartedAt,
			&row.WriterID, &row.CaptainID, &row.SessionID, &row.LastProgressAt, &row.ProgressNote,
			&row.ActionCaptainID, &row.Action, &row.ActionCreatedAt, &row.ActionReason); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ObservationProjections(executionID string) (value0 []storage.ObservationProjection, storageErr error) {
	defer translateError(&storageErr)

	query := `WITH latest AS (
		SELECT o.*,e.item_id,e.state_json,e.handoff_head,e.updated_at AS closed_at,
		row_number() OVER (PARTITION BY o.execution_id ORDER BY o.last_observed_at DESC,o.observed_at DESC,
			o.pr_url,o.head_sha,o.digest) AS rank
		FROM github_observations o JOIN executions e ON e.id=o.execution_id
		WHERE (e.status NOT IN ` + terminalStatusesSQL + ` OR (e.status=bytes('completed')
			AND json_bytes(e.state_json,'final_output','merge_commit') IS NOT NULL
			AND bytes(json_typeof(json_raw(o.observation_json,'deployment')))=bytes('object')))`
	parameters := []any{}
	if executionID != "" {
		query += " AND e.id=?"
		parameters = append(parameters, executionID)
	}
	query += `) SELECT latest.item_id,latest.execution_id,latest.state_json,latest.closed_at,
		latest.observed_at,latest.last_observed_at,latest.observation_json,latest.handoff_head,checked.checked_at,checked.failures_json
		FROM latest LEFT JOIN local_check_results checked ON checked.execution_id=latest.execution_id AND checked.head_sha=latest.head_sha
		WHERE rank=1 ORDER BY latest.execution_id`
	rows, err := tx.conn.QueryContext(tx.ctx, query, parameters...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ObservationProjection{}
	for rows.Next() {
		var row storage.ObservationProjection
		if err := rows.Scan(&row.ItemID, &row.ExecutionID, &row.StateJSON, &row.ClosedAt, &row.ObservedAt,
			&row.LastObservedAt, &row.ObservationJSON, &row.HandoffHead, &row.CheckedAt, &row.FailuresJSON); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ReconcilerHeartbeats() (value0 []storage.ReconcilerHeartbeat, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT runner_id,last_seen FROM reconciler_heartbeats ORDER BY runner_id")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ReconcilerHeartbeat{}
	for rows.Next() {
		var row storage.ReconcilerHeartbeat
		if err := rows.Scan(&row.RunnerID, &row.LastSeen); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}
