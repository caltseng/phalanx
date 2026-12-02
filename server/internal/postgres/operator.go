package postgres

import (
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

const terminalStatusesSQL = "(bytes('completed'),bytes('failed'),bytes('cancelled'))"

// Number retains SQLite INTEGER/REAL identity at the JSON boundary.

const operatorSummarySQL = `SELECT execution.id,execution.item_id,execution.version,execution.created_at,execution.updated_at,
	execution.stage,execution.status,execution.state_json,execution.retry_at,execution.handoff_head,execution.ready_since,
	item.created_at,item.label,item.repository_id,json_bytes(item.request_json,'goal'),title.title,
	execution.queue_priority,execution.dependency_wait_json,json_bytes(item.request_json,'target_branch'),
	progress.last_advanced_at,progress.wait_since,progress.revision_round,
	(SELECT decode(min(encode(started_at,'hex') COLLATE "C"),'hex') FROM attempts WHERE execution_id=execution.id),
	pr.url,pr.number,pr.state,pr.draft,pr.merged,pr.head_sha,pr.additions,pr.deletions,pr.ci,pr.ci_head_sha,pr.duplicate_count,
	coalesce(json_array_length(json_document(execution.dependency_wait_json)),0),
	writer.id,writer.state,writer.runtime,writer.captain_id,writer.session_id,writer.session_url,writer.last_progress_at,
	writer.progress_note,writer.ended_at,writer.nonce,writer.created_at,writer.confirmed_at,writer.abandoned_at,
	writer.building,writer.building_requested_at,
	(SELECT json_bytes(observation.observation_json,'deployment') FROM github_observations observation
		WHERE observation.execution_id=execution.id ORDER BY observation.last_observed_at DESC,observation.observed_at DESC,
			observation.pr_url,observation.head_sha,observation.digest LIMIT 1),
	(SELECT attempt.id FROM attempts attempt WHERE attempt.execution_id=execution.id AND attempt.ended_at IS NULL)
	FROM executions AS execution JOIN work_items AS item ON item.id=execution.item_id
	LEFT JOIN item_titles title ON title.item_id=item.id AND title.revision=(SELECT max(revision) FROM item_titles WHERE item_id=item.id)
	JOIN operator_progress progress ON progress.execution_id=execution.id
	LEFT JOIN operator_pr pr ON pr.execution_id=execution.id
	LEFT JOIN(SELECT execution_id,max(insertion_order) AS latest_row FROM writers GROUP BY execution_id) latest_writer
		ON latest_writer.execution_id=execution.id
	LEFT JOIN writers writer ON writer.insertion_order=latest_writer.latest_row`

func scanOperatorRow(row scanner) (storage.OperatorRow, error) {
	var r storage.OperatorRow
	var number, additions, deletions, duplicates *string
	err := row.Scan(&r.ID, &r.ItemID, &r.Version, &r.CreatedAt, &r.UpdatedAt, &r.Stage, &r.Status, &r.StateJSON,
		&r.RetryAt, &r.HandoffHead, &r.ReadySince, &r.ItemCreatedAt, &r.Label, &r.RepositoryID, &r.Goal, &r.DisplayTitle,
		&r.QueuePriority, &r.DependencyWait, &r.TargetBranch, &r.LastAdvancedAt, &r.WaitSince, &r.RevisionRound, &r.ActiveStartedAt,
		&r.PRURL, &number, &r.PRState, &r.PRDraft, &r.PRMerged, &r.PRHeadSHA, &additions, &deletions,
		&r.PRCI, &r.PRCIHeadSHA, &duplicates, &r.BlockedCount, &r.WriterID, &r.WriterState, &r.WriterRuntime,
		&r.WriterCaptainID, &r.WriterSessionID, &r.WriterSessionURL, &r.WriterProgressAt, &r.WriterProgressNote, &r.WriterEndedAt,
		&r.WriterNonce, &r.WriterCreatedAt, &r.WriterConfirmedAt, &r.WriterAbandonedAt, &r.WriterBuilding, &r.BuildingRequestedAt,
		&r.DeploymentJSON, &r.StageOwner)
	if err != nil {
		return r, err
	}
	for _, metric := range []struct {
		raw  *string
		dest **storage.Number
	}{
		{number, &r.PRNumber}, {additions, &r.PRAdditions}, {deletions, &r.PRDeletions}, {duplicates, &r.DuplicateCount},
	} {
		if metric.raw == nil {
			continue
		}
		var value any
		if integer, parseErr := strconv.ParseInt(*metric.raw, 10, 64); parseErr == nil {
			value = integer
		} else {
			real, parseErr := strconv.ParseFloat(*metric.raw, 64)
			if parseErr != nil || math.IsInf(real, 0) || math.IsNaN(real) {
				return r, errors.New("Stored PR metric is not a finite number")
			}
			value = real
		}
		decoded := new(storage.Number)
		if err := decoded.Scan(value); err != nil {
			return r, err
		}
		*metric.dest = decoded
	}
	return r, err
}

func (tx *Tx) operatorRows(query string, values []any) ([]storage.OperatorRow, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, query, values...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorRow{}
	for rows.Next() {
		row, err := scanOperatorRow(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func sqlCursor(value any) any {
	if number, ok := value.(json.Number); ok {
		integer, err := number.Int64()
		if err == nil {
			return integer
		}
	}
	return value
}

func openBucket(selectSQL string, rank int64, after, through []any, where string, parameters []any, limit int) (string, []any) {
	query := selectSQL + " WHERE execution.status NOT IN " + terminalStatusesSQL +
		" AND(CASE execution.status WHEN bytes('waiting_for_input') THEN 0 ELSE 1 END)=?"
	values := []any{rank}
	if after != nil && sqlCursor(after[0]) == rank {
		query += " AND(execution.created_at,execution.id)>(?,?)"
		values = append(values, after[1], after[2])
	}
	if through != nil && sqlCursor(through[0]) == rank {
		query += " AND(execution.created_at,execution.id)<=(?,?)"
		values = append(values, through[1], through[2])
	}
	query += where + " ORDER BY execution.created_at,execution.id LIMIT ?"
	values = append(values, parameters...)
	values = append(values, limit)
	return query, values
}

func cursorRank(key []any, fallback int64) int64 {
	if key == nil {
		return fallback
	}
	return sqlCursor(key[0]).(int64)
}

func (tx *Tx) OperatorOpenPage(after, through []any, size int, filter storage.OperatorFilter) (value0 []storage.OperatorRow, storageErr error) {
	defer translateError(&storageErr)
	where, parameters := operatorFilterSQL(filter)

	result := []storage.OperatorRow{}
	for rank := cursorRank(after, 0); rank < 2; rank++ {
		if through != nil && rank > cursorRank(through, 1) {
			break
		}
		query, values := openBucket(operatorSummarySQL, rank, after, through, where, parameters, size-len(result))
		bucket, err := tx.operatorRows(query, values)
		if err != nil {
			return nil, err
		}
		result = append(result, bucket...)
		if len(result) == size {
			break
		}
	}
	return result, nil
}

func (tx *Tx) OperatorOpenCandidates(after []any, size int) (value0 [][]any, storageErr error) {
	defer translateError(&storageErr)

	result := [][]any{}
	for rank := cursorRank(after, 0); rank < 2; rank++ {
		query, values := openBucket("SELECT execution.created_at,execution.id FROM executions execution",
			rank, after, nil, "", nil, size-len(result))
		bucket, err := tx.operatorCandidates(query, values, rank)
		if err != nil {
			return nil, err
		}
		result = append(result, bucket...)
		if len(result) == size {
			break
		}
	}
	return result, nil
}

func (tx *Tx) OperatorClosedPage(after, through []any, size int, filter storage.OperatorFilter) (value0 []storage.OperatorRow, storageErr error) {
	defer translateError(&storageErr)
	where, parameters := operatorFilterSQL(filter)

	query := operatorSummarySQL + " WHERE execution.status IN " + terminalStatusesSQL
	values := []any{}
	if after != nil {
		query += " AND(execution.updated_at,execution.id)<(?,?)"
		values = append(values, after...)
	}
	if through != nil {
		query += " AND(execution.updated_at,execution.id)>=(?,?)"
		values = append(values, through...)
	}
	query += where + " ORDER BY execution.updated_at DESC,execution.id DESC LIMIT ?"
	values = append(values, parameters...)
	values = append(values, size)
	return tx.operatorRows(query, values)
}

func (tx *Tx) OperatorClosedCandidates(after []any, floor *string, size int) (value0 [][]any, storageErr error) {
	defer translateError(&storageErr)

	query := "SELECT execution.updated_at,execution.id FROM executions execution WHERE status IN " + terminalStatusesSQL
	values := []any{}
	if after != nil {
		query += " AND(execution.updated_at,execution.id)<(?,?)"
		values = append(values, after...)
	}
	if floor != nil {
		query += " AND execution.updated_at>?"
		values = append(values, *floor)
	}
	query += " ORDER BY execution.updated_at DESC,execution.id DESC LIMIT ?"
	values = append(values, size)
	return tx.operatorCandidates(query, values)
}

func (tx *Tx) operatorCandidates(query string, values []any, prefix ...any) ([][]any, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, query, values...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := [][]any{}
	for rows.Next() {
		var stamp, id string
		if err := rows.Scan(&stamp, &id); err != nil {
			return nil, err
		}
		key := append([]any{}, prefix...)
		result = append(result, append(key, stamp, id))
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorCurrentItem(itemID string) (value0 storage.OperatorRow, storageErr error) {
	defer translateError(&storageErr)

	return scanOperatorRow(tx.conn.QueryRowContext(tx.ctx, operatorSummarySQL+
		" WHERE execution.item_id=? AND NOT EXISTS(SELECT 1 FROM executions later WHERE later.previous_id=execution.id)", itemID))
}

func (tx *Tx) OperatorExecution(executionID string) (value0 storage.OperatorRow, storageErr error) {
	defer translateError(&storageErr)

	return scanOperatorRow(tx.conn.QueryRowContext(tx.ctx, operatorSummarySQL+" WHERE execution.id=?", executionID))
}

func (tx *Tx) OperatorGroupExists(label string) (value0 bool, storageErr error) {
	defer translateError(&storageErr)

	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT EXISTS(SELECT 1 FROM work_items WHERE label=?)", label).Scan(&exists)
	return exists, err
}

func (tx *Tx) OperatorGroup(label string, after []any, limit int) (value0 []storage.OperatorRow, storageErr error) {
	defer translateError(&storageErr)

	query := "WITH group_page AS MATERIALIZED(SELECT item.id FROM work_items item WHERE item.label=?"
	values := []any{label}
	if after != nil {
		query += " AND(item.created_at,item.id)>(?,?)"
		values = append(values, after...)
	}
	query += " ORDER BY item.created_at,item.id LIMIT ?) " + operatorSummarySQL +
		" WHERE item.id IN(SELECT id FROM group_page) AND NOT EXISTS(SELECT 1 FROM executions later WHERE later.previous_id=execution.id)" +
		" ORDER BY item.created_at,item.id"
	values = append(values, limit)
	return tx.operatorRows(query, values)
}

func (tx *Tx) OperatorBrief(itemID string) (value0 *string, value1 *string, storageErr error) {
	defer translateError(&storageErr)

	var criteria, context *string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT json_bytes(request_json,'acceptance_criteria'),json_bytes(request_json,'context_links') FROM work_items WHERE id=?",
		itemID).Scan(&criteria, &context)
	return criteria, context, err
}

func (tx *Tx) OperatorDeadlines(nowMS int64, launchCutoff, closedCutoff string) (value0 []any, storageErr error) {
	defer translateError(&storageErr)

	var retry, ready *int64
	var launch, closed *string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT
		(SELECT max(retry_at) FROM executions WHERE status NOT IN `+terminalStatusesSQL+` AND retry_at<=?),
		(SELECT max(ready_since) FROM executions WHERE status NOT IN `+terminalStatusesSQL+` AND ready_since<=?),
		(SELECT decode(max(encode(created_at,'hex') COLLATE "C"),'hex') FROM writers WHERE ended_at IS NULL AND confirmed_at IS NULL AND created_at<=?),
		(SELECT decode(max(encode(updated_at,'hex') COLLATE "C"),'hex') FROM executions WHERE status IN `+terminalStatusesSQL+` AND updated_at<?)`,
		nowMS, nowMS, launchCutoff, closedCutoff).Scan(&retry, &ready, &launch, &closed)
	return []any{retry, ready, launch, closed}, err
}

func (tx *Tx) OperatorChangeToken() (value0 string, storageErr error) {
	defer translateError(&storageErr)

	var result string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT token FROM operator_change").Scan(&result)
	return result, err
}

func (tx *Tx) OperatorOpenCounts() (value0 []storage.OperatorOpenCount, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT status,dependency_wait_json IS NOT NULL,count(*) FROM executions
		WHERE status NOT IN `+terminalStatusesSQL+` GROUP BY status,dependency_wait_json IS NOT NULL
		ORDER BY status,dependency_wait_json IS NOT NULL`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorOpenCount{}
	for rows.Next() {
		var row storage.OperatorOpenCount
		if err := rows.Scan(&row.Status, &row.Blocked, &row.Count); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorClosedCounts(cutoff string) (value0 map[string]int64, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT outcome,count(*) FROM executions
		WHERE status IN `+terminalStatusesSQL+` AND updated_at>=? GROUP BY outcome`, cutoff)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string]int64{}
	for rows.Next() {
		var name string
		var count int64
		if err := rows.Scan(&name, &count); err != nil {
			return nil, err
		}
		result[name] = count
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorOldestQueue(nowMS int64) (value0 *int64, storageErr error) {
	defer translateError(&storageErr)

	var result *int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT min(ready_since) FROM executions
		WHERE status=bytes('queued') AND dependency_wait_json IS NULL AND ready_since<=?`, nowMS).Scan(&result)
	return result, err
}

func (tx *Tx) OperatorRelatives(executionID string) (value0 *string, value1 *string, storageErr error) {
	defer translateError(&storageErr)

	var previous, next *string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT previous_id,
		(SELECT id FROM executions later WHERE later.previous_id=execution.id)
		FROM executions execution WHERE id=?`, executionID).Scan(&previous, &next)
	return previous, next, err
}

func (tx *Tx) OperatorPrerequisites(executionID string) (value0 []storage.OperatorPrerequisite, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT json_bytes(block.value,'upstream_id'),
		coalesce((SELECT title FROM item_titles WHERE item_id=upstream.id ORDER BY revision DESC LIMIT 1),
			json_bytes(upstream.request_json,'goal')),
		json_bytes(block.value,'milestone'),json_bytes(block.value,'reason')
		FROM executions execution CROSS JOIN LATERAL
			(SELECT bytes(value::text) AS value,key FROM json_array_elements(json_document(execution.dependency_wait_json))
				WITH ORDINALITY AS entry(value,key)) block
		JOIN work_items upstream ON upstream.id=json_bytes(block.value,'upstream_id')
		WHERE execution.id=? ORDER BY block.key`, executionID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorPrerequisite{}
	for rows.Next() {
		var row storage.OperatorPrerequisite
		if err := rows.Scan(&row.ItemID, &row.Title, &row.Milestone, &row.Reason); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorQuestion(executionID string, version int64) (value0 *string, storageErr error) {
	defer translateError(&storageErr)

	var question *string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT json_bytes(details_json,'question') FROM transition_history WHERE execution_id=? AND version=?",
		executionID, version).Scan(&question)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return question, err
}

func (tx *Tx) OperatorEvents(executionID string, after []any, limit int) (value0 []storage.OperatorEvent, storageErr error) {
	defer translateError(&storageErr)

	query := `WITH events AS(
		SELECT event.version,event.event,event.created_at,event.attempt_id,
		json_bytes(event.state_json,'stage') AS stage,json_bytes(event.state_json,'status') AS status,
		CASE WHEN json_bytes(prior.state_json,'stage')<>json_bytes(event.state_json,'stage')
			THEN json_bytes(prior.state_json,'stage') END AS from_stage,
		coalesce(json_bytes(event.details_json,'reason'),
			CASE WHEN event.event=bytes('reply') THEN bytes('Answered by ')||coalesce(json_bytes(event.details_json,'answered_by'),bytes('owner')) END,
			json_bytes(event.state_json,'wait','reason')) AS reason,
		CASE WHEN event.event=bytes('reply') THEN coalesce(json_bytes(event.details_json,'answered_by'),bytes('owner')) END AS answered_by,
		event.details_json AS details,
		0 AS source,NULL::bytea AS k1,NULL::bytea AS k2,NULL::bytea AS k3,0::bigint AS ordinal
		FROM transition_history event LEFT JOIN transition_history prior
			ON prior.execution_id=event.execution_id AND prior.version=event.version-1 WHERE event.execution_id=?
		UNION ALL SELECT observation.version,bytes('github_observation'),observation.observed_at,NULL,
			json_bytes(observed.state_json,'stage'),json_bytes(observed.state_json,'status'),NULL,
			coalesce(bytes('Observed ')||json_bytes(observation.observation_json,'pr','url')||bytes(' ')||
				json_bytes(observation.observation_json,'pr','state')||bytes(' at ')||observation.head_sha,
				bytes('Observed no PR for the item branch')),NULL,NULL,
			1,observation.pr_url,observation.head_sha,observation.digest,0
		FROM github_observations observation JOIN transition_history observed
			ON observed.execution_id=observation.execution_id AND observed.version=observation.version
		WHERE observation.execution_id=?
		UNION ALL SELECT result.version,bytes('local_checks'),result.checked_at,NULL,
			json_bytes(checked.state_json,'stage'),json_bytes(checked.state_json,'status'),NULL,
			CASE WHEN json_array_length(json_document(result.failures_json))=0 THEN bytes('Local checks passed on ') ELSE bytes('Local checks failed on ') END||result.head_sha,
			NULL,NULL,2,result.head_sha,NULL,NULL,0 FROM local_check_results result JOIN transition_history checked
			ON checked.execution_id=result.execution_id AND checked.version=result.version WHERE result.execution_id=?
		UNION ALL SELECT action.version,bytes('captain_action'),action.created_at,NULL,
			json_bytes(acted.state_json,'stage'),json_bytes(acted.state_json,'status'),NULL,
			bytes('Captain ')||substr(action.captain_id,1,8)||bytes(' ')||action.action||bytes(': ')||action.reason,NULL,NULL,
			3,NULL,NULL,NULL,action.insertion_order
		FROM captain_actions action JOIN transition_history acted
			ON acted.execution_id=action.execution_id AND acted.version=action.version WHERE action.execution_id=?)
		SELECT version,event,created_at,attempt_id,stage,status,from_stage,reason,answered_by,details FROM events`
	values := []any{executionID, executionID, executionID, executionID}
	if after != nil {
		query += " WHERE(events.version,events.created_at)<(?,?)"
		values = append(values, sqlCursor(after[0]), after[1])
	}
	query += " ORDER BY events.version DESC,events.created_at DESC,source,k1,k2,k3,ordinal LIMIT ?"
	values = append(values, limit)
	rows, err := tx.conn.QueryContext(tx.ctx, query, values...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorEvent{}
	for rows.Next() {
		var row storage.OperatorEvent
		if err := rows.Scan(&row.Version, &row.Event, &row.CreatedAt, &row.AttemptID, &row.Stage, &row.Status,
			&row.FromStage, &row.Reason, &row.AnsweredBy, &row.Details); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) MusterWriters() (value0 []map[string]any, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT writer.id,writer.item_id,writer.execution_id,writer.captain_id,
		writer.state,writer.session_id,writer.session_url,writer.last_progress_at
		FROM writers writer JOIN executions execution ON execution.id=writer.execution_id
		WHERE writer.ended_at IS NULL AND writer.abandoned_at IS NULL AND execution.status NOT IN `+terminalStatusesSQL+`
		ORDER BY writer.id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []map[string]any{}
	for rows.Next() {
		var id, item, execution, captain, state string
		var session, url, progress *string
		if err := rows.Scan(&id, &item, &execution, &captain, &state, &session, &url, &progress); err != nil {
			return nil, err
		}
		result = append(result, map[string]any{"id": id, "item_id": item, "execution_id": execution, "captain_id": captain,
			"state": state, "session_id": session, "session_url": url, "last_progress_at": progress})
	}
	return result, rows.Err()
}

func operatorFilterSQL(filter storage.OperatorFilter) (string, []any) {
	where, parameters := "", []any{}
	for _, entry := range []struct {
		column string
		value  *string
	}{
		{"item.repository_id", filter.Repository}, {"item.label", filter.Label},
		{"execution.status", filter.Status}, {"execution.stage", filter.Stage},
		{"execution.outcome", filter.Outcome},
	} {
		if entry.value != nil {
			where += " AND " + entry.column + "=?"
			parameters = append(parameters, *entry.value)
		}
	}
	if filter.ClosedAfter != nil {
		where += " AND execution.updated_at>?"
		parameters = append(parameters, *filter.ClosedAfter)
	}
	if filter.Query != nil {
		query := *filter.Query
		number := any(nil)
		digits := strings.TrimPrefix(query, "#")
		if len(digits) > 0 && len(digits) <= 18 {
			valid := true
			for _, digit := range digits {
				valid = valid && digit >= '0' && digit <= '9'
			}
			if valid {
				value, err := strconv.ParseInt(digits, 10, 64)
				if err == nil {
					number = value
				}
			}
		}
		where += ` AND(position(ascii_lower(?) IN ascii_lower(json_bytes(item.request_json,'goal')))>0
			OR position(ascii_lower(?) IN ascii_lower(title.title))>0
			OR execution.item_id=? OR execution.id=? OR pr.url=?
			OR (json_typeof(json_document(pr.number))='number' AND convert_from(pr.number,'UTF8')::numeric=?))`
		parameters = append(parameters, query, query, query, query, query, number)
	}
	return where, parameters
}
