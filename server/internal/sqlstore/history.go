package sqlstore

import (
	"encoding/json"
	"fmt"
	"sort"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) executionColumns() string {
	return `id, previous_id, version, created_at, updated_at, state_json,
	ready_since, retry_at, retry_count, coalesce(dependency_wait_json, '[]')`
}

type scanner interface {
	Scan(...any) error
}

func scanExecution(row scanner) (storage.Execution, error) {
	var result storage.Execution
	var state, dependencies string
	err := row.Scan(&result.ID, &result.PreviousID, &result.Version, &result.CreatedAt, &result.UpdatedAt,
		&state, &result.ReadySince, &result.RetryAt, &result.RetryCount, &dependencies)
	result.State = json.RawMessage(state)
	result.UnmetDependencies = json.RawMessage(dependencies)
	return result, err
}

func (tx *Tx) Execution(itemID, executionID string) (storage.Execution, error) {
	return scanExecution(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+tx.executionColumns()+" FROM executions WHERE item_id=? AND id=?", itemID, executionID))
}

func (tx *Tx) Executions(itemID string) ([]storage.Execution, error) {
	rows, err := tx.conn.QueryContext(tx.ctx,
		"SELECT "+tx.executionColumns()+" FROM executions WHERE item_id=? ORDER BY created_at, id", itemID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.Execution{}
	for rows.Next() {
		execution, err := scanExecution(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, execution)
	}
	return result, rows.Err()
}

func (tx *Tx) UnclassifiedCancellations(after storage.CancellationEvent, limit int) ([]storage.CancellationEvent, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT h.execution_id,e.item_id,h.version,h.details_json
		FROM transition_history h JOIN executions e ON e.id=h.execution_id
		WHERE (h.execution_id,h.version)>(?,?) AND h.event=`+tx.text("cancel")+`
		AND coalesce(`+tx.json("h.details_json", "reason_category")+`,`+tx.text("")+`)=`+tx.text("")+`
		ORDER BY h.execution_id,h.version LIMIT ?`, after.ExecutionID, after.Version, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var result []storage.CancellationEvent
	for rows.Next() {
		var event storage.CancellationEvent
		if err := rows.Scan(&event.ExecutionID, &event.ItemID, &event.Version, &event.Details); err != nil {
			return nil, err
		}
		result = append(result, event)
	}
	return result, rows.Err()
}

func (tx *Tx) BackfillCancellation(event storage.CancellationEvent, details string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE transition_history SET details_json=? WHERE execution_id=? AND version=?",
		details, event.ExecutionID, event.Version)
	return err
}

func (tx *Tx) Title(itemID string) (storage.DisplayTitle, error) {
	result := storage.DisplayTitle{ItemID: itemID}
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT revision, title, changed_by, created_at FROM item_titles WHERE item_id=? ORDER BY revision DESC LIMIT 1",
		itemID).Scan(&result.Revision, &result.Title, &result.ChangedBy, &result.CreatedAt)
	if err == storage.ErrNotFound {
		return result, nil
	}
	return result, err
}

func (tx *Tx) InsertTitle(itemID string, revision int64, title *string, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		`INSERT INTO item_titles (item_id,revision,title,changed_by,created_at) VALUES (?, ?, ?, `+tx.text("owner")+`, ?)`, itemID, revision, title, now)
	return err
}

func (tx *Tx) Draft(executionID, revision string) (string, error) {
	var result string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT markdown FROM report_drafts WHERE execution_id=? AND revision=?", executionID, revision).Scan(&result)
	return result, err
}

func (tx *Tx) Timeline(executionID string) ([]storage.TimelineEvent, error) {
	result := []storage.TimelineEvent{}
	states := map[int64]json.RawMessage{}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT version, event, attempt_id, created_at, details_json, state_json
		FROM transition_history WHERE execution_id=? ORDER BY version`, executionID)
	if err != nil {
		return nil, err
	}
	for rows.Next() {
		var event storage.TimelineEvent
		var details, state string
		if err := rows.Scan(&event.Version, &event.Event, &event.AttemptID, &event.CreatedAt, &details, &state); err != nil {
			rows.Close()
			return nil, err
		}
		event.Details, event.State = json.RawMessage(details), json.RawMessage(state)
		states[event.Version] = event.State
		result = append(result, event)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return nil, err
	}
	rows.Close()
	// Decode unrestricted strings in Go, not through PostgreSQL text/JSONB.
	// Source rank/key order preserves the SQLite append order on equal ties.
	rows, err = tx.conn.QueryContext(tx.ctx, `SELECT version,event,stamp,a,b,c FROM (
		SELECT version,`+tx.text("github_observation")+` AS event,observed_at AS stamp,
			`+tx.sql("observation_json", "bytes(observation_json)")+` AS a,last_observed_at AS b,`+tx.sql("NULL", "NULL::bytea")+` AS c,
			0 AS source,pr_url AS k1,head_sha AS k2,digest AS k3,`+tx.sql("0", "0::bigint")+` AS ordinal
			FROM github_observations WHERE execution_id=?
		UNION ALL SELECT version,`+tx.text("local_checks")+`,checked_at,head_sha,`+tx.sql("failures_json", "bytes(failures_json)")+`,NULL,
			1,head_sha,NULL,NULL,0 FROM local_check_results WHERE execution_id=?
		UNION ALL SELECT version,`+tx.text("captain_action")+`,created_at,captain_id,action,reason,
			2,NULL,NULL,NULL,`+tx.ordinal()+` FROM captain_actions WHERE execution_id=?
		) evidence ORDER BY source,k1,k2,k3,ordinal`, executionID, executionID, executionID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var event storage.TimelineEvent
		var first string
		var second, third *string
		if err := rows.Scan(&event.Version, &event.Event, &event.CreatedAt, &first, &second, &third); err != nil {
			return nil, err
		}
		var details any
		switch event.Event {
		case "github_observation":
			var observation map[string]json.RawMessage
			if err := json.Unmarshal([]byte(first), &observation); err != nil {
				return nil, err
			}
			stamp, err := json.Marshal(second)
			if err != nil {
				return nil, err
			}
			observation["last_observed_at"] = stamp
			details = observation
		case "local_checks":
			if second == nil {
				return nil, fmt.Errorf("Stored local checks have no failures")
			}
			details = map[string]any{"head": first, "failures": json.RawMessage(*second)}
		case "captain_action":
			details = map[string]any{"captain_id": first, "action": second, "reason": third}
		}
		state, ok := states[event.Version]
		if !ok {
			return nil, fmt.Errorf("Timeline evidence references absent transition version %d", event.Version)
		}
		encoded, err := json.Marshal(details)
		if err != nil {
			return nil, err
		}
		event.Details, event.State = encoded, state
		result = append(result, event)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	sort.SliceStable(result, func(i, j int) bool {
		if result[i].Version != result[j].Version {
			return result[i].Version < result[j].Version
		}
		return result[i].CreatedAt < result[j].CreatedAt
	})
	return result, nil
}
