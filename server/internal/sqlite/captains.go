package sqlite

import "strings"

type Captain struct {
	ID, SessionRef, CharterRevision, State, CreatedAt, HeartbeatAt string
	PickupJSON, FocusJSON, SessionsJSON                            string
	ParentID, HandoffNote, EndingAt                                *string
	WakeCount, ReinforcedInterval                                  int64
	CompactionCount                                                *int64
	RegistryRemovalJSON                                            *string
}

const captainColumns = `id,session_ref,charter_revision,state,created_at,heartbeat_at,
	pickup_json,focus_json,sessions_json,parent_id,handoff_note,ending_at,wake_count,reinforced_interval,compaction_count,
	(SELECT response_json FROM request_receipts WHERE scope='captain-removal' AND idempotency_key=captains.id)`

const registeredCaptain = `NOT EXISTS (SELECT 1 FROM request_receipts WHERE scope='captain-removal' AND idempotency_key=captains.id)`

func scanCaptain(row scanner) (Captain, error) {
	var result Captain
	err := row.Scan(&result.ID, &result.SessionRef, &result.CharterRevision, &result.State, &result.CreatedAt,
		&result.HeartbeatAt, &result.PickupJSON, &result.FocusJSON, &result.SessionsJSON,
		&result.ParentID, &result.HandoffNote, &result.EndingAt, &result.WakeCount, &result.ReinforcedInterval, &result.CompactionCount, &result.RegistryRemovalJSON)
	return result, err
}

func (tx *Tx) Captain(id string) (Captain, error) {
	return scanCaptain(tx.conn.QueryRowContext(tx.ctx, "SELECT "+captainColumns+" FROM captains WHERE id=?", id))
}

func (tx *Tx) Captains(limit int) ([]Captain, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT "+captainColumns+" FROM captains WHERE "+registeredCaptain+" ORDER BY state='ended',heartbeat_at DESC,id LIMIT ?", limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []Captain{}
	for rows.Next() {
		row, err := scanCaptain(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) AllCaptains() ([]Captain, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT "+captainColumns+" FROM captains ORDER BY heartbeat_at,id")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []Captain{}
	for rows.Next() {
		row, err := scanCaptain(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) InsertCaptain(id, reference, revision, pickup, now string, parentID *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO captains
		(id,session_ref,charter_revision,parent_id,state,created_at,heartbeat_at,pickup_json)
		VALUES (?,?,?,?,'active',?,?,?)`, id, reference, revision, parentID, now, now, pickup)
	return err
}

func (tx *Tx) CaptainPickup(id, pickup string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE captains SET pickup_json=? WHERE id=?", pickup, id)
	return err
}

func (tx *Tx) CaptainHeartbeat(id, revision, state, focus, sessions, now string, wake int64, handoff, ending *string, compaction *int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE captains SET charter_revision=?,wake_count=?,state=?,focus_json=?,sessions_json=?,
		handoff_note=?,heartbeat_at=?,ending_at=?,compaction_count=? WHERE id=?`,
		revision, wake, state, focus, sessions, handoff, now, ending, compaction, id)
	return err
}

func (tx *Tx) CaptainReinforcement(id string, interval int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE captains SET reinforced_interval=max(reinforced_interval,?) WHERE id=?", interval, id)
	return err
}

func (tx *Tx) CaptainHasOpenWriters(id string) (bool, error) {
	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT EXISTS(SELECT 1 FROM writers WHERE captain_id=? AND ended_at IS NULL)", id).Scan(&exists)
	return exists, err
}

func (tx *Tx) InsertCaptainAction(id, executionID, captainID string, version int64, action, reason, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "INSERT INTO captain_actions VALUES (?,?,?,?,?,?,?)",
		id, executionID, captainID, version, action, reason, now)
	return err
}

type CaptainIntent struct {
	WriterID    string `json:"writer_id"`
	ItemID      string `json:"item_id"`
	ExecutionID string `json:"execution_id"`
	Nonce       string `json:"nonce"`
	CreatedAt   string `json:"created_at"`
}

type EndedCaptainWriter struct {
	ID             string  `json:"id"`
	ItemID         string  `json:"item_id"`
	ExecutionID    string  `json:"execution_id"`
	SessionID      *string `json:"session_id"`
	EndedAt        *string `json:"ended_at"`
	EndReason      *string `json:"end_reason"`
	ArchiveOutcome *string `json:"archive_outcome"`
	ArchiveReason  *string `json:"archive_reason"`
}

type CaptainDetails struct {
	OpenIntents            []CaptainIntent      `json:"open_intents"`
	Successors             []string             `json:"successors"`
	CleanupPending         int64                `json:"cleanup_pending"`
	EndedWriters           []EndedCaptainWriter `json:"ended_writers"`
	HasHistoricalSuccessor bool                 `json:"-"`
}

func (tx *Tx) CaptainDetailsBatch(captainIDs []string) (map[string]CaptainDetails, error) {
	result := make(map[string]CaptainDetails, len(captainIDs))
	parameters := make([]any, 0, len(captainIDs))
	for _, id := range captainIDs {
		if _, exists := result[id]; exists {
			continue
		}
		result[id] = CaptainDetails{OpenIntents: []CaptainIntent{}, Successors: []string{}, EndedWriters: []EndedCaptainWriter{}}
		parameters = append(parameters, id)
	}
	if len(parameters) == 0 {
		return result, nil
	}
	placeholders := strings.TrimSuffix(strings.Repeat("?,", len(parameters)), ",")
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT captain_id,id,item_id,execution_id,nonce,created_at FROM writers
		WHERE captain_id IN (`+placeholders+`) AND confirmed_at IS NULL AND abandoned_at IS NULL AND ended_at IS NULL
		ORDER BY created_at,id`, parameters...)
	if err != nil {
		return result, err
	}
	for rows.Next() {
		var captainID, id, item, execution, nonce, created string
		if err := rows.Scan(&captainID, &id, &item, &execution, &nonce, &created); err != nil {
			rows.Close()
			return result, err
		}
		detail := result[captainID]
		detail.OpenIntents = append(detail.OpenIntents, CaptainIntent{WriterID: id, ItemID: item, ExecutionID: execution, Nonce: nonce, CreatedAt: created})
		result[captainID] = detail
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return result, err
	}
	rows.Close()
	rows, err = tx.conn.QueryContext(tx.ctx, "SELECT parent_id,id,"+registeredCaptain+" FROM captains WHERE parent_id IN ("+placeholders+") ORDER BY created_at,id", parameters...)
	if err != nil {
		return result, err
	}
	for rows.Next() {
		var captainID, id string
		var registered bool
		if err := rows.Scan(&captainID, &id, &registered); err != nil {
			rows.Close()
			return result, err
		}
		detail := result[captainID]
		detail.HasHistoricalSuccessor = true
		if registered {
			detail.Successors = append(detail.Successors, id)
		}
		result[captainID] = detail
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return result, err
	}
	rows.Close()
	rows, err = tx.conn.QueryContext(tx.ctx, `SELECT w.captain_id,count(*) FROM writers w LEFT JOIN session_archives a ON a.session_id=w.session_id
		WHERE w.captain_id IN (`+placeholders+`) AND w.session_id IS NOT NULL
		AND (w.ended_at IS NULL OR a.outcome IS NULL OR a.outcome='blocked') GROUP BY w.captain_id`, parameters...)
	if err != nil {
		return result, err
	}
	for rows.Next() {
		var captainID string
		var pending int64
		if err := rows.Scan(&captainID, &pending); err != nil {
			rows.Close()
			return result, err
		}
		detail := result[captainID]
		detail.CleanupPending = pending
		result[captainID] = detail
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return result, err
	}
	rows.Close()
	rows, err = tx.conn.QueryContext(tx.ctx, `SELECT captain_id,id,item_id,execution_id,session_id,ended_at,end_reason,archive_outcome,archive_reason
		FROM (SELECT w.captain_id,w.id,w.item_id,w.execution_id,w.session_id,w.ended_at,w.end_reason,
			a.outcome AS archive_outcome,a.reason AS archive_reason,
			row_number() OVER (PARTITION BY w.captain_id ORDER BY a.updated_at,w.ended_at,w.id) AS position
			FROM writers w LEFT JOIN session_archives a ON a.session_id=w.session_id
			WHERE w.captain_id IN (`+placeholders+`) AND w.ended_at IS NOT NULL AND w.session_id IS NOT NULL
			AND (a.outcome IS NULL OR a.outcome='blocked'))
		WHERE position<=100 ORDER BY captain_id,position`, parameters...)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var captainID, id, item, execution string
		var session, ended, reason, outcome, archiveReason *string
		if err := rows.Scan(&captainID, &id, &item, &execution, &session, &ended, &reason, &outcome, &archiveReason); err != nil {
			return result, err
		}
		detail := result[captainID]
		detail.EndedWriters = append(detail.EndedWriters, EndedCaptainWriter{ID: id, ItemID: item, ExecutionID: execution,
			SessionID: session, EndedAt: ended, EndReason: reason, ArchiveOutcome: outcome, ArchiveReason: archiveReason})
		result[captainID] = detail
	}
	return result, rows.Err()
}

type CaptainInventory struct {
	Session, SessionsJSON string
}

func (tx *Tx) CaptainInventories() ([]CaptainInventory, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT session_ref,sessions_json FROM captains WHERE `+registeredCaptain+`
		ORDER BY heartbeat_at,rowid`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []CaptainInventory{}
	for rows.Next() {
		var row CaptainInventory
		if err := rows.Scan(&row.Session, &row.SessionsJSON); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}
