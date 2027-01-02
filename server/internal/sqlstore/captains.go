package sqlstore

import (
	"fmt"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) captainColumns() string {
	return tx.captainColumnsWith("sessions_json")
}

// captainColumnsWith substitutes the stored inventory column, so summaries can skip its transfer.
func (tx *Tx) captainColumnsWith(sessions string) string {
	return `id,session_ref,charter_revision,state,created_at,heartbeat_at,
	pickup_json,focus_json,` + sessions + `,parent_id,handoff_note,ending_at,wake_count,reinforced_interval,compaction_count,
	(SELECT response_json FROM request_receipts WHERE scope=` + tx.text("captain-removal") + ` AND idempotency_key=captains.id),
	(SELECT response_json FROM request_receipts WHERE scope=` + tx.text(storage.CaptainWakeScope) + ` AND idempotency_key=captains.id||` + tx.text("@") + `||captains.heartbeat_at),
	(SELECT response_json FROM request_receipts WHERE scope=` + tx.text(storage.CaptainWakeWatermarkScope) + ` AND idempotency_key=captains.id)`
}

func (tx *Tx) registeredCaptain() string {
	return `NOT EXISTS (SELECT 1 FROM request_receipts WHERE scope=` + tx.text("captain-removal") + ` AND idempotency_key=captains.id)`
}

func scanCaptain(row scanner) (storage.Captain, error) {
	var result storage.Captain
	err := row.Scan(&result.ID, &result.SessionRef, &result.CharterRevision, &result.State, &result.CreatedAt,
		&result.HeartbeatAt, &result.PickupJSON, &result.FocusJSON, &result.SessionsJSON,
		&result.ParentID, &result.HandoffNote, &result.EndingAt, &result.WakeCount, &result.ReinforcedInterval, &result.CompactionCount,
		&result.RegistryRemovalJSON, &result.WakeJSON, &result.WakeWatermarkJSON)
	return result, err
}

func (tx *Tx) Captain(id string) (storage.Captain, error) {
	return scanCaptain(tx.conn.QueryRowContext(tx.ctx, "SELECT "+tx.captainColumns()+" FROM captains WHERE id=?", id))
}

func (tx *Tx) CaptainBriefing(id string) (storage.CaptainBriefing, error) {
	var result storage.CaptainBriefing
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT captain_id,acknowledged_revision,issued_revision,
		acknowledged_authority,acknowledged_digest,acknowledged_snapshot_json,pending_revision,pending_authority,
		pending_digest,pending_snapshot_json,pending_payload_json,pending_full,updated_at
		FROM captain_briefings WHERE captain_id=?`, id).Scan(&result.CaptainID, &result.AcknowledgedRevision,
		&result.IssuedRevision, &result.AcknowledgedAuthority, &result.AcknowledgedDigest,
		&result.AcknowledgedSnapshotJSON, &result.PendingRevision, &result.PendingAuthority, &result.PendingDigest,
		&result.PendingSnapshotJSON, &result.PendingPayloadJSON, &result.PendingFull, &result.UpdatedAt)
	return result, err
}

func (tx *Tx) SaveCaptainBriefing(briefing storage.CaptainBriefing) error {
	pendingFull := int64(0)
	if briefing.PendingFull {
		pendingFull = 1
	}
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO captain_briefings (captain_id,acknowledged_revision,
		issued_revision,acknowledged_authority,acknowledged_digest,acknowledged_snapshot_json,pending_revision,
		pending_authority,pending_digest,pending_snapshot_json,pending_payload_json,pending_full,updated_at)
		VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
		ON CONFLICT (captain_id) DO UPDATE SET acknowledged_revision=excluded.acknowledged_revision,
		issued_revision=excluded.issued_revision,acknowledged_authority=excluded.acknowledged_authority,
		acknowledged_digest=excluded.acknowledged_digest,acknowledged_snapshot_json=excluded.acknowledged_snapshot_json,
		pending_revision=excluded.pending_revision,pending_authority=excluded.pending_authority,
		pending_digest=excluded.pending_digest,pending_snapshot_json=excluded.pending_snapshot_json,
		pending_payload_json=excluded.pending_payload_json,pending_full=excluded.pending_full,
		updated_at=excluded.updated_at`,
		briefing.CaptainID, briefing.AcknowledgedRevision, briefing.IssuedRevision, briefing.AcknowledgedAuthority,
		briefing.AcknowledgedDigest, briefing.AcknowledgedSnapshotJSON, briefing.PendingRevision,
		briefing.PendingAuthority, briefing.PendingDigest, briefing.PendingSnapshotJSON, briefing.PendingPayloadJSON,
		pendingFull, briefing.UpdatedAt)
	return err
}

// Captains returns rows without their session inventories unless inventories is set.
func (tx *Tx) Captains(limit int, inventories bool) ([]storage.Captain, error) {
	columns := tx.captainColumns()
	if !inventories {
		columns = tx.captainColumnsWith(tx.text("[]"))
	}
	return tx.selectCaptains(columns, "WHERE "+tx.registeredCaptain()+` ORDER BY state=`+tx.text("ended")+`,heartbeat_at DESC,id LIMIT ?`, limit)
}

func (tx *Tx) AllCaptains() ([]storage.Captain, error) {
	return tx.captains("ORDER BY heartbeat_at,id")
}

func (tx *Tx) OpenCaptainsBySession(sessionRef string) ([]storage.Captain, error) {
	return tx.captains(`WHERE `+tx.lower("session_ref")+`=`+tx.lower("?")+` AND state!=`+tx.text("ended")+` AND `+tx.registeredCaptain(), sessionRef)
}

func (tx *Tx) captains(clause string, args ...any) ([]storage.Captain, error) {
	return tx.selectCaptains(tx.captainColumns(), clause, args...)
}

func (tx *Tx) selectCaptains(columns, clause string, args ...any) ([]storage.Captain, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT "+columns+" FROM captains "+clause, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.Captain{}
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
		VALUES (?,?,?,?,`+tx.text("active")+`,?,?,?)`, id, reference, revision, parentID, now, now, pickup)
	return err
}

func (tx *Tx) CaptainPickup(id, pickup string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE captains SET pickup_json=? WHERE id=?", pickup, id)
	return err
}

func (tx *Tx) RefreshCaptainHeartbeat(id, previous, now string) error {
	if _, err := tx.conn.ExecContext(tx.ctx, "UPDATE captains SET heartbeat_at=? WHERE id=?", now, id); err != nil {
		return err
	}
	// Preserve the wake declaration bound to this heartbeat without adding another receipt.
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE request_receipts SET idempotency_key=? WHERE scope=? AND idempotency_key=?",
		storage.CaptainWakeKey(id, now), storage.CaptainWakeScope, storage.CaptainWakeKey(id, previous))
	return err
}

func (tx *Tx) CaptainHeartbeat(id, revision, state, focus, sessions, now string, wake int64, handoff, ending *string, compaction *int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE captains SET charter_revision=?,wake_count=?,state=?,focus_json=?,sessions_json=?,
		handoff_note=?,heartbeat_at=?,ending_at=?,compaction_count=? WHERE id=?`,
		revision, wake, state, focus, sessions, handoff, now, ending, compaction, id)
	return err
}

func (tx *Tx) CaptainReinforcement(id string, interval int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE captains SET reinforced_interval="+tx.sql("max", "greatest")+"(reinforced_interval,?) WHERE id=?", interval, id)
	return err
}

func (tx *Tx) CaptainHasOpenWriters(id string) (bool, error) {
	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT EXISTS(SELECT 1 FROM writers WHERE captain_id=? AND ended_at IS NULL)", id).Scan(&exists)
	return exists, err
}

func (tx *Tx) OpenCaptainWriters(id string) ([]storage.OpenCaptainWriter, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT id,item_id,execution_id,confirmed_at IS NOT NULL,abandoned_at IS NOT NULL
		FROM writers WHERE captain_id=? AND ended_at IS NULL ORDER BY created_at,id`, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OpenCaptainWriter{}
	for rows.Next() {
		var row storage.OpenCaptainWriter
		if err := rows.Scan(&row.ID, &row.ItemID, &row.ExecutionID, &row.Confirmed, &row.Abandoned); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) TransferCaptainWriters(from, to string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE writers SET captain_id=? WHERE captain_id=? AND ended_at IS NULL", to, from)
	return err
}

func (tx *Tx) AssignWriterCaptain(writerID, captainID string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE writers SET captain_id=? WHERE id=? AND ended_at IS NULL", captainID, writerID)
	return err
}

// OpenItemHandoffs maps each open execution the owner handed to a Captain to its handoff record.
func (tx *Tx) OpenItemHandoffs() (map[string]string, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT execution.id,receipt.response_json FROM request_receipts AS receipt
		JOIN executions AS execution ON execution.id=receipt.idempotency_key
		WHERE receipt.scope=? AND execution.status NOT IN (`+tx.text("completed")+`,`+tx.text("failed")+`,`+tx.text("cancelled")+`)`,
		storage.ItemHandoffScope)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string]string{}
	for rows.Next() {
		var id, record string
		if err := rows.Scan(&id, &record); err != nil {
			return nil, err
		}
		result[id] = record
	}
	return result, rows.Err()
}

func (tx *Tx) AbandonCaptainIntents(id, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE writers SET abandoned_at=? WHERE captain_id=?
		AND confirmed_at IS NULL AND abandoned_at IS NULL AND ended_at IS NULL`, now, id)
	return err
}

// EndCaptain ends a registration without moving its heartbeat, so removal evidence still binds to it.
func (tx *Tx) EndCaptain(id, note, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE captains SET state=`+tx.text("ended")+`,handoff_note=?,
		ending_at=coalesce(ending_at,?) WHERE id=?`, note, now, id)
	return err
}

func (tx *Tx) InsertCaptainAction(id, executionID, captainID string, version int64, action, reason, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO captain_actions (id,execution_id,captain_id,version,action,reason,created_at) VALUES (?,?,?,?,?,?,?)`,
		id, executionID, captainID, version, action, reason, now)
	return err
}

// CaptainDetailsBatch reads the rolling ended-writer window only when endedWriters is set.
func (tx *Tx) CaptainDetailsBatch(captainIDs []string, endedWriters bool) (map[string]storage.CaptainDetails, error) {
	result := make(map[string]storage.CaptainDetails, len(captainIDs))
	parameters := make([]any, 0, len(captainIDs))
	for _, id := range captainIDs {
		if _, exists := result[id]; exists {
			continue
		}
		result[id] = storage.CaptainDetails{OpenIntents: []storage.CaptainIntent{}, Successors: []string{}, EndedWriters: []storage.EndedCaptainWriter{}}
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
		detail.OpenIntents = append(detail.OpenIntents, storage.CaptainIntent{WriterID: id, ItemID: item, ExecutionID: execution, Nonce: nonce, CreatedAt: created})
		result[captainID] = detail
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return result, err
	}
	rows.Close()
	rows, err = tx.conn.QueryContext(tx.ctx, "SELECT parent_id,id,"+tx.registeredCaptain()+" FROM captains WHERE parent_id IN ("+placeholders+") ORDER BY created_at,id", parameters...)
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
		AND (w.ended_at IS NULL OR a.outcome IS NULL OR a.outcome=`+tx.text("blocked")+`) GROUP BY w.captain_id`, parameters...)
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
	if !endedWriters {
		return result, nil
	}
	rows, err = tx.conn.QueryContext(tx.ctx, `SELECT captain_id,id,item_id,execution_id,session_id,ended_at,end_reason,archive_outcome,archive_reason
		FROM (SELECT w.captain_id,w.id,w.item_id,w.execution_id,w.session_id,w.ended_at,w.end_reason,
			a.outcome AS archive_outcome,a.reason AS archive_reason,
			row_number() OVER (PARTITION BY w.captain_id ORDER BY a.updated_at NULLS FIRST,w.ended_at,w.id) AS position
			FROM writers w LEFT JOIN session_archives a ON a.session_id=w.session_id
			WHERE w.captain_id IN (`+placeholders+`) AND w.ended_at IS NOT NULL AND w.session_id IS NOT NULL
			AND (a.outcome IS NULL OR a.outcome=`+tx.text("blocked")+`))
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
		detail.EndedWriters = append(detail.EndedWriters, storage.EndedCaptainWriter{ID: id, ItemID: item, ExecutionID: execution,
			SessionID: session, EndedAt: ended, EndReason: reason, ArchiveOutcome: outcome, ArchiveReason: archiveReason})
		result[captainID] = detail
	}
	return result, rows.Err()
}

func (tx *Tx) CaptainInventories() ([]storage.CaptainInventory, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT session_ref,sessions_json FROM captains WHERE `+tx.registeredCaptain()+`
		ORDER BY heartbeat_at,`+tx.ordinal())
	if err != nil {
		return nil, err
	}
	return scanInventories(rows)
}

// CaptainInventoryVersions lists registered Captains in inventory order without reading their
// inventories. Each heartbeat rewrites heartbeat_at; PostgreSQL adds xmin, which every
// rewrite changes, so other instances' writes are seen. SQLite has a single serving process,
// whose writes the application tracks itself.
func (tx *Tx) CaptainInventoryVersions() ([]storage.CaptainInventoryVersion, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT id,session_ref,heartbeat_at,`+tx.sql("0", "xmin::text::bigint")+`
		FROM captains WHERE `+tx.registeredCaptain()+` ORDER BY heartbeat_at,`+tx.ordinal())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.CaptainInventoryVersion{}
	for rows.Next() {
		var row storage.CaptainInventoryVersion
		var heartbeat string
		var xmin int64
		if err := rows.Scan(&row.ID, &row.Session, &heartbeat, &xmin); err != nil {
			return nil, err
		}
		row.Version = fmt.Sprintf("%s|%d", heartbeat, xmin)
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) CaptainInventoriesByID(ids []string) (map[string]string, error) {
	result := map[string]string{}
	if len(ids) == 0 {
		return result, nil
	}
	args := make([]any, len(ids))
	for i, id := range ids {
		args[i] = id
	}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT id,sessions_json FROM captains WHERE id IN (`+
		strings.TrimSuffix(strings.Repeat("?,", len(ids)), ",")+`)`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var id, sessions string
		if err := rows.Scan(&id, &sessions); err != nil {
			return nil, err
		}
		result[id] = sessions
	}
	return result, rows.Err()
}
func scanInventories(rows *rows) ([]storage.CaptainInventory, error) {
	defer rows.Close()
	result := []storage.CaptainInventory{}
	for rows.Next() {
		var row storage.CaptainInventory
		if err := rows.Scan(&row.Session, &row.SessionsJSON); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}
