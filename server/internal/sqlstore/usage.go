package sqlstore

import (
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) usageTimestampMicros(value string) string {
	// Stored fractions have six digits. Parse only whole seconds as UTC, then subtract
	// the offset explicitly because SQL timestamp parsers reject some valid RFC3339 offsets.
	whole := `substr(` + value + `,1,19) || 'Z'`
	seconds := tx.sql(`CAST(strftime('%s', `+whole+`) AS bigint)`, `CAST(EXTRACT(EPOCH FROM (`+whole+`)::timestamptz) AS bigint)`)
	zone := `substr(` + value + `,length(` + value + `)-5,6)`
	offset := `CASE WHEN substr(` + value + `,length(` + value + `),1)='Z' THEN 0 ELSE
		(CASE WHEN substr(` + zone + `,1,1)='-' THEN -1 ELSE 1 END) *
		(CAST(substr(` + zone + `,2,2) AS integer)*3600 + CAST(substr(` + zone + `,5,2) AS integer)*60) END`
	fraction := `CASE WHEN substr(` + value + `,20,1)='.' THEN CAST(substr(` + value + `,21,6) AS integer) ELSE 0 END`
	return `(` + seconds + ` - (` + offset + `))*1000000 + (` + fraction + `)`
}

func (tx *Tx) usageBackfill(group, selector string, filter storage.UsageBackfillFilter, parameters ...any) (map[string][]storage.UsageBackfillRow, error) {
	// PostgreSQL text extraction rejects escaped NUL even in unrelated strings.
	// Only the comparison uses the sanitized copy; the view returns the original JSON.
	const postgresObservation = `replace(observation,E'\\u0000',E'\\ufffd')::json`
	status := tx.sql(`json_extract(observation,'$.status')`, `bytes(`+postgresObservation+`->>'status')`)
	cutoff := tx.usageTimestampMicros(tx.sql(`json_extract(observation,'$.cutoff')`, `(`+postgresObservation+`->>'cutoff')`))
	ended := tx.usageTimestampMicros(tx.sql("ended_at", `convert_from(ended_at,'UTF8')`))
	args := []any{}
	for _, runtime := range filter.Runtimes {
		args = append(args, runtime)
	}
	args = append(args, parameters...)
	args = append(args, filter.PendingStatus, filter.Limit)
	rows, err := tx.conn.QueryContext(tx.ctx, `WITH candidates AS (
		SELECT `+group+` AS group_id,w.id,w.item_id,w.execution_id,w.session_id,
		w.created_at,w.ended_at,w.runtime,COALESCE(u.failure_json,u.snapshot_json) AS observation,a.outcome
		FROM writers w JOIN executions e ON e.id=w.execution_id
		LEFT JOIN writer_usage u ON u.writer_id=w.id
		LEFT JOIN session_archives a ON a.session_id=w.session_id
		WHERE (w.runtime IN (`+strings.TrimSuffix(strings.Repeat("?,", len(filter.Runtimes)), ",")+`) OR u.writer_id IS NOT NULL)
		AND e.status IN (`+tx.text("completed")+`,`+tx.text("failed")+`,`+tx.text("cancelled")+`)
		AND w.session_id IS NOT NULL AND w.confirmed_at IS NOT NULL AND w.ended_at IS NOT NULL
		AND `+selector+`
	), ranked AS (
		SELECT *, ROW_NUMBER() OVER (PARTITION BY group_id
			ORDER BY CASE WHEN outcome IS NULL OR outcome=`+tx.text("blocked")+` THEN 0 ELSE 1 END,ended_at,id) AS position
		FROM candidates
		WHERE (`+status+` <> ? AND (`+cutoff+`) = (`+ended+`)) IS NOT TRUE
	)
	SELECT group_id,id,item_id,execution_id,session_id,created_at,ended_at,runtime,observation,outcome
	FROM ranked WHERE position <= ? ORDER BY group_id,position`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string][]storage.UsageBackfillRow{}
	for rows.Next() {
		var key string
		var row storage.UsageBackfillRow
		if err := rows.Scan(&key, &row.WriterID, &row.ItemID, &row.ExecutionID, &row.SessionID,
			&row.CreatedAt, &row.EndedAt, &row.Runtime, &row.Observation, &row.ArchiveOutcome); err != nil {
			return nil, err
		}
		result[key] = append(result[key], row)
	}
	return result, rows.Err()
}

func (tx *Tx) ArchiveUsageBackfill(sessionID string, filter storage.UsageBackfillFilter) ([]storage.UsageBackfillRow, error) {
	groups, err := tx.usageBackfill("w.session_id", "w.session_id=?", filter, sessionID)
	return groups[sessionID], err
}

func (tx *Tx) CaptainUsageBackfill(captainIDs []string, filter storage.UsageBackfillFilter) (map[string][]storage.UsageBackfillRow, error) {
	if len(captainIDs) == 0 {
		return nil, nil
	}
	parameters := make([]any, 0, len(captainIDs))
	for _, id := range captainIDs {
		parameters = append(parameters, id)
	}
	return tx.usageBackfill("w.captain_id", "w.captain_id IN ("+strings.TrimSuffix(strings.Repeat("?,", len(parameters)), ",")+")", filter, parameters...)
}

func (tx *Tx) UsageRecord(writerID string) (*storage.UsageRecord, error) {
	var row storage.UsageRecord
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT sequence,observed_at,snapshot_json,failure_json FROM writer_usage WHERE writer_id=?", writerID).
		Scan(&row.Sequence, &row.ObservedAt, &row.SnapshotJSON, &row.FailureJSON)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &row, err
}

func (tx *Tx) SaveUsage(writerID string, sequence int64, observedAt string, snapshot, failure *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO writer_usage (writer_id,sequence,observed_at,snapshot_json,failure_json) VALUES (?,?,?,?,?)
		ON CONFLICT(writer_id) DO UPDATE SET sequence=excluded.sequence,observed_at=excluded.observed_at,
		snapshot_json=excluded.snapshot_json,failure_json=excluded.failure_json`,
		writerID, sequence, observedAt, snapshot, failure)
	return err
}

func (tx *Tx) UsageProjection(itemID string) ([]storage.UsageProjectionRow, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT writer.id,writer.execution_id,writer.runtime,writer.session_id,
		writer.created_at,writer.ended_at,usage.snapshot_json,usage.failure_json,
		(SELECT count(*) FROM writers AS other WHERE other.session_id=writer.session_id)
		FROM writers AS writer LEFT JOIN writer_usage AS usage ON usage.writer_id=writer.id
		WHERE writer.item_id=? ORDER BY writer.created_at,writer.id`, itemID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.UsageProjectionRow{}
	for rows.Next() {
		var row storage.UsageProjectionRow
		if err := rows.Scan(&row.WriterID, &row.ExecutionID, &row.Runtime, &row.SessionID, &row.CreatedAt, &row.EndedAt,
			&row.SnapshotJSON, &row.FailureJSON, &row.Bindings); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}
