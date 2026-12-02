package postgres

import (
	"database/sql"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) Archive(sessionID string) (value0 *storage.Archive, storageErr error) {
	defer translateError(&storageErr)

	var result storage.Archive
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT session_id,outcome,reason,reported_by,updated_at FROM session_archives WHERE session_id=?",
		sessionID).Scan(&result.SessionID, &result.Outcome, &result.Reason, &result.ReportedBy, &result.UpdatedAt)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) ArchiveWriters(sessionID string) (value0 []storage.ArchiveWriter, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT w.id,w.item_id,w.execution_id,w.ended_at,
		EXISTS (SELECT 1 FROM writers active WHERE active.item_id=w.item_id AND active.ended_at IS NULL)
		FROM writers w WHERE w.session_id=? ORDER BY w.insertion_order`, sessionID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ArchiveWriter{}
	for rows.Next() {
		var row storage.ArchiveWriter
		if err := rows.Scan(&row.ID, &row.ItemID, &row.ExecutionID, &row.EndedAt, &row.ItemActive); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) RecordArchive(sessionID, outcome, reason, reportedBy, now string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO session_archives (session_id,outcome,reason,reported_by,updated_at) VALUES (?,?,?,?,?)
		ON CONFLICT(session_id) DO UPDATE SET outcome=excluded.outcome,reason=excluded.reason,
		reported_by=excluded.reported_by,updated_at=excluded.updated_at`, sessionID, outcome, reason, reportedBy, now)
	return err
}
