package sqlstore

import (
	"encoding/json"
	"errors"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) UncoveredWaits() ([]storage.UncoveredWait, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT r.id,e.item_id,e.id,e.version,`+tx.json("i.request_json", "target_branch")+` FROM executions e
		JOIN transition_history h ON h.execution_id=e.id AND h.version=e.version
		JOIN work_items i ON i.id=e.item_id
		JOIN repositories r ON r.id=e.queue_repository
		WHERE e.status=`+tx.text("waiting_for_input")+` AND h.event=`+tx.text("uncovered")+`
		AND h.attempt_id IS NULL ORDER BY e.updated_at,e.id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	waits := []storage.UncoveredWait{}
	for rows.Next() {
		var wait storage.UncoveredWait
		if err := rows.Scan(&wait.RepositoryID, &wait.ItemID, &wait.ExecutionID, &wait.Version, &wait.TargetBranch); err != nil {
			return nil, err
		}
		waits = append(waits, wait)
	}
	return waits, rows.Err()
}

func (tx *Tx) HasUncoveredWait(executionID string, version int64) (bool, error) {
	var found bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM transition_history
		WHERE execution_id=? AND version=? AND event=`+tx.text("uncovered")+` AND attempt_id IS NULL)`,
		executionID, version).Scan(&found)
	return found, err
}

func (tx *Tx) Inbox(limit int, afterTime, afterID string) ([]storage.InboxEntry, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT queued.item_id, queued.id, queued.stage, queued.version,
		queued.updated_at, queued.state_json, history.details_json FROM (
		SELECT id, item_id, stage, version, updated_at, state_json
		FROM executions WHERE status=`+tx.text("waiting_for_input")+` AND (updated_at,id)>(?,?)
		ORDER BY updated_at,id LIMIT ?) AS queued
		JOIN transition_history AS history ON history.execution_id=queued.id AND history.version=queued.version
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
