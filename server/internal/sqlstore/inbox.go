package sqlstore

import (
	"encoding/json"
	"errors"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// Skip events that advance the version without opening or closing an input wait,
// including readiness revocation, which keeps an active question waiting.
// Select the transition even if it has no question, so an older wait cannot leak through.
func (tx *Tx) inputWaitVersion(id, version string) string {
	return `(SELECT version FROM transition_history WHERE execution_id=` + id + ` AND version<=` + version +
		` AND event NOT IN (` + tx.text("steer") + `,` + tx.text("independent_review_required") + `,` +
		tx.text("independent_review") + `,` + tx.text("ready_revoked") + `,` + tx.text("host_merge") + `) ORDER BY version DESC LIMIT 1)`
}

func (tx *Tx) InputWaitDetails(id string, version int64) (string, error) {
	var details string
	err := tx.conn.QueryRowContext(tx.ctx,
		`SELECT details_json FROM transition_history WHERE execution_id=? AND version=`+
			tx.inputWaitVersion("?", "?"), id, id, version).Scan(&details)
	return details, err
}

func (tx *Tx) Inbox(limit int, afterTime, afterID string) ([]storage.InboxEntry, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT queued.item_id, queued.id, queued.stage, queued.version,
		queued.updated_at, queued.state_json, history.details_json FROM (
		SELECT id, item_id, stage, version, updated_at, state_json
		FROM executions WHERE status=`+tx.text("waiting_for_input")+` AND (updated_at,id)>(?,?)
		ORDER BY updated_at,id LIMIT ?) AS queued
		JOIN transition_history AS history ON history.execution_id=queued.id AND history.version=`+
		tx.inputWaitVersion("queued.id", "queued.version")+`
		ORDER BY queued.updated_at, queued.id`, afterTime, afterID, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.InboxEntry{}
	for rows.Next() {
		var entry storage.InboxEntry
		var stateJSON, detailsJSON string
		if err := rows.Scan(&entry.ItemID, &entry.ExecutionID, &entry.Stage, &entry.Version, &entry.WaitingSince,
			&stateJSON, &detailsJSON); err != nil {
			return nil, err
		}
		var state, details map[string]json.RawMessage
		if err := json.Unmarshal([]byte(stateJSON), &state); err != nil {
			return nil, err
		}
		if err := json.Unmarshal([]byte(detailsJSON), &details); err != nil {
			return nil, err
		}
		wait, ok := state["wait"]
		if !ok {
			return nil, errors.New("Stored input-wait state has no wait field")
		}
		entry.Wait, entry.Question = wait, details["question"]
		result = append(result, entry)
	}
	return result, rows.Err()
}
