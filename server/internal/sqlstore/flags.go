package sqlstore

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func scanFlag(row scanner) (storage.FlagRecord, error) {
	var result storage.FlagRecord
	err := row.Scan(&result.Kind, &result.ItemID, &result.ExecutionID, &result.CaptainID, &result.Reason,
		&result.Recovery, &result.NotifyOwner, &result.FirstSeen, &result.UpdatedAt)
	return result, err
}

const flagColumns = "kind,item_id,execution_id,captain_id,reason,recovery,notify_owner,first_seen,updated_at"

func (tx *Tx) StoredFlags(executionID string) ([]storage.FlagRecord, error) {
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

func (tx *Tx) FlagSubjects(executionIDs []string) ([]storage.FlagSubject, error) {
	keys, err := json.Marshal(executionIDs)
	if err != nil {
		return nil, err
	}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT execution.id,item.repository_id,`+tx.json("item.request_json", "goal")+`,title.title,
		COALESCE(`+tx.json("execution.state_json", "primary_pr")+`,pr.url)
		FROM executions execution JOIN work_items item ON item.id=execution.item_id
		LEFT JOIN item_titles title
		ON title.item_id=item.id AND title.revision=(SELECT max(revision) FROM item_titles WHERE item_id=item.id)
		LEFT JOIN operator_pr pr ON pr.execution_id=execution.id
		WHERE execution.id IN (`+tx.jsonStrings()+`)`, string(keys))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.FlagSubject{}
	for rows.Next() {
		var row storage.FlagSubject
		if err := rows.Scan(&row.ExecutionID, &row.RepositoryID, &row.Goal, &row.DisplayTitle, &row.PRURL); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) RaiseFlag(row storage.FlagRecord) (storage.FlagRecord, error) {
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

func (tx *Tx) ClearFlag(kind, itemID, executionID, captainID string) (bool, error) {
	result, err := tx.conn.ExecContext(tx.ctx, "DELETE FROM flags WHERE kind=? AND item_id=? AND execution_id=? AND captain_id=?",
		kind, itemID, executionID, captainID)
	if err != nil {
		return false, err
	}
	count, err := result.RowsAffected()
	return count > 0, err
}

func (tx *Tx) waitingOnHold() string {
	return `e.status=` + tx.text("waiting_for_external") + ` AND ` + tx.json("e.state_json", "external_hold") + ` IS NOT NULL
		AND ` + tx.json("e.state_json", "stopping") + ` IS NULL
		AND (e.stage!=` + tx.text("delivery") + ` OR COALESCE(w.building,0)=0)`
}

func (tx *Tx) FlagWriters(executionID string) ([]storage.FlagWriter, error) {
	query := `SELECT w.id,w.execution_id,w.item_id,w.captain_id,w.runtime,w.nonce,w.state,w.session_id,w.created_at,
		w.confirmed_at,w.state_reported_at,w.last_progress_at,w.progress_note,w.building,w.building_requested_at,p.last_advanced_at,
		(e.stage=` + tx.text("delivery") + ` AND ` + tx.waitingOnHold() + `)
		FROM writers w JOIN executions e ON e.id=w.execution_id JOIN operator_progress p ON p.execution_id=w.execution_id
		WHERE w.ended_at IS NULL AND e.status NOT IN ` + tx.terminalStatuses()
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
			&row.ProgressNote, &row.Building, &row.BuildingRequestedAt, &row.LastAdvancedAt, &row.DeliveryHeld); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) OverdueQueue(cutoffMS int64) ([]storage.QueueProjection, error) {
	result := []storage.QueueProjection{}
	err := tx.visitReadyQueue(cutoffMS, ` ORDER BY e.ready_since,e.id`, nil, func(row storage.QueueProjection) (bool, error) {
		result = append(result, row)
		return true, nil
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

func (tx *Tx) VisitOverdueQueue(cutoffMS int64, visit func(storage.QueueProjection) (bool, error)) error {
	return tx.visitReadyQueue(cutoffMS, "", nil, visit)
}

func (tx *Tx) VisitOperatorReadyQueue(cutoffMS int64, after *storage.OperatorCursor, visit func(storage.QueueProjection) (bool, error)) error {
	// Match operator_open so the dashboard can seek and stream without sorting the queue.
	ordered := " AND e.status NOT IN " + tx.terminalStatuses() +
		" AND (CASE e.status WHEN " + tx.text("waiting_for_input") + " THEN 0 ELSE 1 END)=1"
	var args []any
	if after != nil {
		ordered += ` AND (e.created_at,e.id)>(?,?)`
		args = append(args, after.Stamp, after.ID)
	}
	return tx.visitReadyQueue(cutoffMS, ordered+` ORDER BY e.created_at,e.id`, args, visit)
}

// VisitDispatchQueue streams ready queued executions in Captain pickup order: priority, then age.
func (tx *Tx) VisitDispatchQueue(cutoffMS int64, visit func(storage.QueueProjection) (bool, error)) error {
	return tx.visitReadyQueue(cutoffMS, ` ORDER BY CASE WHEN e.queue_priority<0 THEN e.queue_priority+3
		ELSE e.queue_priority END DESC,e.created_at,e.id`, nil, visit)
}

func (tx *Tx) visitReadyQueue(cutoffMS int64, suffix string, parameters []any, visit func(storage.QueueProjection) (bool, error)) error {
	query := `SELECT e.id,e.item_id,e.queue_repository,e.stage,e.state_json,
		e.created_at,e.ready_since,e.retry_at,e.dependency_wait_json FROM executions e WHERE e.status=` + tx.text("queued") + `
		AND e.ready_since<=? AND e.dependency_wait_json IS NULL
		AND NOT EXISTS(SELECT 1 FROM writers WHERE execution_id=e.id AND ended_at IS NULL)`
	rows, err := tx.conn.QueryContext(tx.ctx, query+suffix, append([]any{cutoffMS}, parameters...)...)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var row storage.QueueProjection
		if err := rows.Scan(&row.ID, &row.ItemID, &row.RepositoryID, &row.Stage, &row.StateJSON,
			&row.CreatedAt, &row.ReadySince, &row.RetryAt, &row.DependencyWait); err != nil {
			return err
		}
		more, err := visit(row)
		if err != nil {
			return err
		}
		if !more {
			return rows.Close()
		}
	}
	return rows.Err()
}

func (tx *Tx) ActiveCaptainHolds() ([]storage.CaptainHold, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT action.execution_id,action.captain_id,action.reason
		FROM captain_actions AS action JOIN executions AS execution ON execution.id=action.execution_id
		WHERE action.action=`+tx.text("held")+` AND execution.status=`+tx.text("queued")+` AND action.version=execution.version
		AND NOT EXISTS(SELECT 1 FROM captain_actions AS latest
			WHERE latest.execution_id=action.execution_id AND latest.version=action.version
			AND (latest.created_at,latest.`+tx.ordinal()+`)>(action.created_at,action.`+tx.ordinal()+`))`)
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

func (tx *Tx) OldestOpenWork() (*string, error) {
	var stamp *string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+tx.aggregateText("min", "created_at")+" FROM executions WHERE status NOT IN "+tx.terminalStatuses()).Scan(&stamp)
	return stamp, err
}

func (tx *Tx) RegisteredSessionReferences() ([]storage.SessionReference, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT session_id, runtime FROM writers WHERE ended_at IS NULL AND session_id IS NOT NULL
		UNION SELECT session_ref, '' FROM captains WHERE state!=`+tx.text("ended")+` ORDER BY 1`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.SessionReference{}
	for rows.Next() {
		var value storage.SessionReference
		if err := rows.Scan(&value.Reference, &value.Runtime); err != nil {
			return nil, err
		}
		result = append(result, value)
	}
	return result, rows.Err()
}

func (tx *Tx) ArchivedSessions(sessionIDs []string) (map[string]bool, error) {
	result := map[string]bool{}
	// Bound SQL parameters without round-tripping native IDs through database JSON.
	for batch := range slices.Chunk(sessionIDs, 500) {
		args := make([]any, len(batch))
		for i, id := range batch {
			args[i] = id
		}
		if err := tx.collectArchivedSessions(result, args); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func (tx *Tx) collectArchivedSessions(result map[string]bool, args []any) error {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT session_id FROM session_archives WHERE session_id IN (?"+
		strings.Repeat(",?", len(args)-1)+")", args...)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var value string
		if err := rows.Scan(&value); err != nil {
			return err
		}
		result[value] = true
	}
	return rows.Err()
}

// UnresolvedArchives leaves out sessions kept open by a known runtime limit, which needs no action.
func (tx *Tx) UnresolvedArchives(limit int) ([]storage.UnresolvedArchive, error) {
	rows, err := tx.conn.QueryContext(tx.ctx,
		`SELECT session_id,outcome,reason,updated_at FROM session_archives WHERE outcome!=`+tx.text("archived")+`
		AND NOT (outcome=`+tx.text("blocked")+` AND reason LIKE ?) ORDER BY updated_at LIMIT ?`, storage.AppSessionKept+"%", limit)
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

func (tx *Tx) ActiveOverdue(cutoff, executionID string, limit int) ([]storage.ActiveWorkProjection, error) {
	query := `SELECT e.id,e.item_id,e.stage,e.status,e.state_json,
		(SELECT ` + tx.aggregateText("min", "started_at") + ` FROM attempts WHERE execution_id=e.id) AS started_at,
		w.id,w.captain_id,w.session_id,w.last_progress_at,w.progress_note,
		a.captain_id,a.action,a.created_at,a.reason
		FROM executions e LEFT JOIN writers w ON w.execution_id=e.id AND w.ended_at IS NULL
		LEFT JOIN captain_actions a ON a.` + tx.ordinal() + `=(SELECT latest.` + tx.ordinal() + ` FROM captain_actions latest
			WHERE latest.execution_id=e.id ORDER BY latest.created_at DESC,latest.` + tx.ordinal() + ` DESC LIMIT 1)
		WHERE e.status NOT IN ` + tx.terminalStatuses() + ` AND (SELECT ` + tx.aggregateText("min", "a.started_at") + ` FROM attempts a WHERE a.execution_id=e.id)<?
		AND NOT (` + tx.waitingOnHold() + `)`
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

func (tx *Tx) QuarantineWaits(executionID string) ([]storage.QuarantineWait, error) {
	query := `SELECT item_id,id,state_json FROM executions WHERE stage=` + tx.text("development") +
		` AND status=` + tx.text("waiting_for_external") +
		` AND ` + tx.json("state_json", "quarantine_soak", "merged_at") + ` IS NOT NULL`
	var parameters []any
	if executionID != "" {
		query += " AND id=?"
		parameters = append(parameters, executionID)
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query, parameters...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var result []storage.QuarantineWait
	for rows.Next() {
		var row storage.QuarantineWait
		if err := rows.Scan(&row.ItemID, &row.ExecutionID, &row.StateJSON); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) ObservationProjections(executionID string) ([]storage.ObservationProjection, error) {
	open := `e.status NOT IN ` + tx.terminalStatuses()
	merged := `e.status=` + tx.text("completed") + ` AND ` + tx.json("e.state_json", "final_output", "merge_commit") + ` IS NOT NULL`
	deployment := tx.sql("json_type(o.observation_json,'$.deployment')", "bytes(json_typeof(o.observation_json::json -> 'deployment'))") + `=` + tx.text("object")
	const observationOrder = `o.last_observed_at DESC,o.observed_at DESC,o.pr_url,o.head_sha,o.digest`
	scope, single, parameters := "", "", []any{}
	rank := `row_number() OVER (PARTITION BY o.execution_id ORDER BY ` + observationOrder + `)`
	if executionID != "" {
		scope = " AND e.id=?"
		// One execution needs only its newest eligible row, so seek operator_observed instead of ranking history.
		rank, single = "1", " AND o.execution_id=? ORDER BY "+observationOrder+" LIMIT 1"
		parameters = append(parameters, executionID)
	}
	query := `WITH latest AS (
		SELECT o.*,e.item_id,e.state_json,e.handoff_head,e.updated_at AS closed_at,
		` + rank + ` AS rank
		FROM github_observations o JOIN executions e ON e.id=o.execution_id
		WHERE (` + open + ` OR (` + merged + ` AND ` + deployment + `))` + single + `
		) SELECT latest.item_id,latest.execution_id,latest.state_json,latest.closed_at,
		latest.observed_at,latest.last_observed_at,latest.observation_json,latest.handoff_head,checked.checked_at,checked.failures_json
		FROM latest LEFT JOIN local_check_results checked ON checked.execution_id=latest.execution_id AND checked.head_sha=latest.head_sha
		WHERE rank=1 ORDER BY latest.execution_id`
	if tx.conn.dialect == Postgres {
		// Seek the latest eligible row per execution via operator_observed. Test deployment
		// object presence before LIMIT, but leave state and expiry handling to the evaluator.
		query = `SELECT e.item_id,e.id,e.state_json,e.updated_at,
			latest.observed_at,latest.last_observed_at,latest.observation_json,e.handoff_head,checked.checked_at,checked.failures_json
			FROM executions e JOIN LATERAL (
				SELECT o.observed_at,o.last_observed_at,o.observation_json,o.head_sha
				FROM github_observations o WHERE o.execution_id=e.id AND (` + open + ` OR ` + deployment + `)
				ORDER BY ` + observationOrder + ` LIMIT 1
			) latest ON true
			LEFT JOIN local_check_results checked ON checked.execution_id=e.id AND checked.head_sha=latest.head_sha
			WHERE (` + open + ` OR (` + merged + `))` + scope + ` ORDER BY e.id`
	}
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

func (tx *Tx) ReconcilerHeartbeats() ([]storage.ReconcilerHeartbeat, error) {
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
