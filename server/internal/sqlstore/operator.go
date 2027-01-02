package sqlstore

import (
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) terminalStatuses() string {
	return "(" + tx.text("completed") + "," + tx.text("failed") + "," + tx.text("cancelled") + ")"
}

const operatorFinalizationStalled = `EXISTS (SELECT 1 FROM report_finalizations AS finalization
	WHERE finalization.execution_id=execution.id AND finalization.due_at IS NULL)`

const latestOperatorObservation = ` FROM github_observations observation
	WHERE observation.execution_id=execution.id ORDER BY observation.last_observed_at DESC,observation.observed_at DESC,
		observation.pr_url,observation.head_sha,observation.digest LIMIT 1`

func (tx *Tx) operatorSummary() string {
	return `SELECT execution.id,execution.item_id,execution.version,execution.created_at,execution.updated_at,
	execution.stage,execution.status,execution.state_json,execution.retry_at,execution.handoff_head,execution.ready_since,
	item.created_at,item.label,item.repository_id,` + tx.json("item.request_json", "goal") + `,title.title,
	execution.queue_priority,execution.dependency_wait_json,` + tx.json("item.request_json", "target_branch") + `,
	progress.last_advanced_at,progress.wait_since,progress.revision_round,
	(SELECT ` + tx.aggregateText("min", "started_at") + ` FROM attempts WHERE execution_id=execution.id),
		(SELECT ` + tx.aggregateText("min", "attempt.started_at") + ` FROM executions AS history
		 JOIN attempts AS attempt ON attempt.execution_id=history.id
		 WHERE history.item_id=item.id AND history.` + tx.ordinal() + `<=execution.` + tx.ordinal() + `),
	pr.url,pr.number,pr.state,pr.draft,pr.merged,pr.head_sha,pr.additions,pr.deletions,pr.ci,pr.ci_head_sha,pr.duplicate_count,
	coalesce((SELECT ` + tx.json("observation.observation_json", "pr", "mergeable") + `=` + tx.sql("0", "bytes('false')") + `
		FROM github_observations observation
		WHERE observation.execution_id=execution.id AND observation.pr_url=pr.url AND observation.head_sha=pr.head_sha
		ORDER BY observation.last_observed_at DESC,observation.observed_at DESC,observation.digest LIMIT 1),false),
	coalesce(json_array_length(` + tx.sql("execution.dependency_wait_json", "json_document(execution.dependency_wait_json)") + `),0),
	writer.id,writer.state,writer.runtime,writer.captain_id,writer.session_id,writer.session_url,writer.last_progress_at,
	writer.progress_note,writer.ended_at,writer.nonce,writer.created_at,writer.confirmed_at,writer.abandoned_at,
	writer.building,writer.building_requested_at,
	(SELECT ` + tx.json("observation.observation_json", "deployment") + latestOperatorObservation + `),
	(SELECT attempt.id FROM attempts attempt WHERE attempt.execution_id=execution.id AND attempt.ended_at IS NULL),
	CASE WHEN execution.status=` + tx.text("cancelled") + ` THEN
		(SELECT stop.details_json FROM transition_history stop WHERE stop.execution_id=execution.id
		 AND stop.event=` + tx.text("cancel") + ` ORDER BY stop.version DESC LIMIT 1)
	END, ` + operatorFinalizationStalled + `
	FROM executions AS execution JOIN work_items AS item ON item.id=execution.item_id
	LEFT JOIN item_titles title ON title.item_id=item.id AND title.revision=(SELECT max(revision) FROM item_titles WHERE item_id=item.id)
	JOIN operator_progress progress ON progress.execution_id=execution.id
	LEFT JOIN operator_pr pr ON pr.execution_id=execution.id
	LEFT JOIN(SELECT execution_id,max(` + tx.ordinal() + `) AS latest_row FROM writers GROUP BY execution_id) latest_writer
		ON latest_writer.execution_id=execution.id
	LEFT JOIN writers writer ON writer.` + tx.ordinal() + `=latest_writer.latest_row`
}

func scanOperatorRow(row scanner) (storage.OperatorRow, error) {
	var r storage.OperatorRow
	var number, additions, deletions, duplicates any
	err := row.Scan(&r.ID, &r.ItemID, &r.Version, &r.CreatedAt, &r.UpdatedAt, &r.Stage, &r.Status, &r.StateJSON,
		&r.RetryAt, &r.HandoffHead, &r.ReadySince, &r.ItemCreatedAt, &r.Label, &r.RepositoryID, &r.Goal, &r.DisplayTitle,
		&r.QueuePriority, &r.DependencyWait, &r.TargetBranch, &r.LastAdvancedAt, &r.WaitSince, &r.RevisionRound, &r.ActiveStartedAt,
		&r.ItemActiveStartedAt,
		&r.PRURL, &number, &r.PRState, &r.PRDraft, &r.PRMerged, &r.PRHeadSHA, &additions, &deletions,
		&r.PRCI, &r.PRCIHeadSHA, &duplicates, &r.PRConflict, &r.BlockedCount, &r.WriterID, &r.WriterState, &r.WriterRuntime,
		&r.WriterCaptainID, &r.WriterSessionID, &r.WriterSessionURL, &r.WriterProgressAt, &r.WriterProgressNote, &r.WriterEndedAt,
		&r.WriterNonce, &r.WriterCreatedAt, &r.WriterConfirmedAt, &r.WriterAbandonedAt, &r.WriterBuilding, &r.BuildingRequestedAt,
		&r.DeploymentJSON, &r.StageOwner, &r.CancellationJSON, &r.FinalizationStalled)
	if err != nil {
		return r, err
	}
	for _, metric := range []struct {
		raw  any
		dest **storage.Number
	}{
		{number, &r.PRNumber}, {additions, &r.PRAdditions}, {deletions, &r.PRDeletions}, {duplicates, &r.DuplicateCount},
	} {
		if metric.raw == nil {
			continue
		}
		value := metric.raw
		if bytes, ok := value.([]byte); ok {
			value = string(bytes)
		}
		// PostgreSQL retains JSON number spelling as bytes; SQLite already
		// supplies INTEGER/REAL values whose identity must not be coerced.
		if text, ok := value.(string); ok {
			if integer, parseErr := strconv.ParseInt(text, 10, 64); parseErr == nil {
				value = integer
			} else {
				real, parseErr := strconv.ParseFloat(text, 64)
				if parseErr != nil || math.IsInf(real, 0) || math.IsNaN(real) {
					return r, errors.New("Stored PR metric is not a finite number")
				}
				value = real
			}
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

func (tx *Tx) openBucket(selectSQL string, rank int64, after, through *storage.OperatorCursor, where string, parameters []any, limit int) (string, []any) {
	query := selectSQL + " WHERE execution.status NOT IN " + tx.terminalStatuses() +
		` AND(CASE WHEN execution.status=` + tx.text("waiting_for_input") + ` OR ` + operatorFinalizationStalled + ` THEN 0 ELSE 1 END)=?`
	values := []any{rank}
	if after != nil && cursorRank(after, -1) == rank {
		query += " AND(execution.created_at,execution.id)>(?,?)"
		values = append(values, after.Stamp, after.ID)
	}
	if through != nil && cursorRank(through, -1) == rank {
		query += " AND(execution.created_at,execution.id)<=(?,?)"
		values = append(values, through.Stamp, through.ID)
	}
	query += where + " ORDER BY execution.created_at,execution.id LIMIT ?"
	values = append(values, parameters...)
	values = append(values, limit)
	return query, values
}

func cursorRank(key *storage.OperatorCursor, fallback int64) int64 {
	if key == nil || key.Rank == nil {
		return fallback
	}
	return *key.Rank
}

func (tx *Tx) OperatorOpenPage(after, through *storage.OperatorCursor, size int, filter storage.OperatorFilter) ([]storage.OperatorRow, error) {
	where, parameters := tx.operatorFilterSQL(filter)

	result := []storage.OperatorRow{}
	for rank := cursorRank(after, 0); rank < 2; rank++ {
		if through != nil && rank > cursorRank(through, 1) {
			break
		}
		query, values := tx.openBucket(tx.operatorSummary(), rank, after, through, where, parameters, size-len(result))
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

func (tx *Tx) OperatorOpenCandidates(after *storage.OperatorCursor, size int) ([]storage.OperatorCursor, error) {
	result := []storage.OperatorCursor{}
	for rank := cursorRank(after, 0); rank < 2; rank++ {
		query, values := tx.openBucket("SELECT execution.created_at,execution.id FROM executions execution",
			rank, after, nil, "", nil, size-len(result))
		bucket, err := tx.operatorCandidates(query, values, &rank)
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

func (tx *Tx) OperatorClosedPage(after, through *storage.OperatorCursor, size int, filter storage.OperatorFilter) ([]storage.OperatorRow, error) {
	where, parameters := tx.operatorFilterSQL(filter)

	condition := " WHERE execution.status IN " + tx.terminalStatuses()
	values := []any{}
	if after != nil {
		condition += " AND(execution.updated_at,execution.id)<(?,?)"
		values = append(values, after.Stamp, after.ID)
	}
	if through != nil {
		condition += " AND(execution.updated_at,execution.id)>=(?,?)"
		values = append(values, through.Stamp, through.ID)
	}
	const order = " ORDER BY execution.updated_at DESC,execution.id DESC"
	query := tx.operatorSummary() + condition + where + order + " LIMIT ?"
	if filter.PendingReadyPR || filter.PendingTerminalPR || filter.DeploymentCheck != nil {
		candidates := `WITH candidates AS MATERIALIZED (
			SELECT execution.id FROM executions execution
			JOIN work_items item ON item.id=execution.item_id`
		if filter.PendingReadyPR || filter.ClosedView != "" || filter.Query != nil {
			candidates += " LEFT JOIN operator_pr pr ON pr.execution_id=execution.id"
		}
		if filter.Query != nil {
			candidates += " LEFT JOIN item_titles title ON title.item_id=item.id AND title.revision=(SELECT max(revision) FROM item_titles WHERE item_id=item.id)"
		}
		query = candidates + condition + where + order + " LIMIT ?) " + tx.operatorSummary() +
			" JOIN candidates ON candidates.id=execution.id" + order
	}
	values = append(values, parameters...)
	values = append(values, size)
	return tx.operatorRows(query, values)
}

func (tx *Tx) OperatorClosedCandidates(after *storage.OperatorCursor, floor *string, size int) ([]storage.OperatorCursor, error) {
	query := "SELECT execution.updated_at,execution.id FROM executions execution WHERE status IN " + tx.terminalStatuses()
	values := []any{}
	if after != nil {
		query += " AND(execution.updated_at,execution.id)<(?,?)"
		values = append(values, after.Stamp, after.ID)
	}
	if floor != nil {
		query += " AND execution.updated_at>?"
		values = append(values, *floor)
	}
	query += " ORDER BY execution.updated_at DESC,execution.id DESC LIMIT ?"
	values = append(values, size)
	return tx.operatorCandidates(query, values, nil)
}

func (tx *Tx) operatorCandidates(query string, values []any, rank *int64) ([]storage.OperatorCursor, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, query, values...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorCursor{}
	for rows.Next() {
		key := storage.OperatorCursor{Rank: rank}
		if err := rows.Scan(&key.Stamp, &key.ID); err != nil {
			return nil, err
		}
		result = append(result, key)
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorCurrentItem(itemID string) (storage.OperatorRow, error) {
	return scanOperatorRow(tx.conn.QueryRowContext(tx.ctx, tx.operatorSummary()+
		" WHERE execution.item_id=? AND NOT EXISTS(SELECT 1 FROM executions later WHERE later.previous_id=execution.id)", itemID))
}

func (tx *Tx) OperatorExecution(executionID string) (storage.OperatorRow, error) {
	return scanOperatorRow(tx.conn.QueryRowContext(tx.ctx, tx.operatorSummary()+" WHERE execution.id=?", executionID))
}

func (tx *Tx) OperatorItemTitles(ids []string) ([]storage.OperatorItemTitle, error) {
	keys, err := json.Marshal(ids)
	if err != nil {
		return nil, err
	}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT item.id,`+tx.json("item.request_json", "goal")+`,title.title,
		execution.dependency_wait_json,pr.url
		FROM work_items item LEFT JOIN item_titles title
		ON title.item_id=item.id AND title.revision=(SELECT max(revision) FROM item_titles WHERE item_id=item.id)
		LEFT JOIN executions execution ON execution.item_id=item.id
			AND NOT EXISTS(SELECT 1 FROM executions later WHERE later.previous_id=execution.id)
		LEFT JOIN operator_pr pr ON pr.execution_id=execution.id
		WHERE item.id IN (`+tx.jsonStrings()+`)`, string(keys))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var result []storage.OperatorItemTitle
	for rows.Next() {
		var item storage.OperatorItemTitle
		if err := rows.Scan(&item.ItemID, &item.Goal, &item.DisplayTitle, &item.DependencyWait, &item.PRURL); err != nil {
			return nil, err
		}
		result = append(result, item)
	}
	return result, rows.Err()
}

func (tx *Tx) OperatorGroupExists(label string) (bool, error) {
	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT EXISTS(SELECT 1 FROM work_items WHERE label=?)", label).Scan(&exists)
	return exists, err
}

func (tx *Tx) OperatorGroup(label string, after *storage.OperatorCursor, limit int) ([]storage.OperatorRow, error) {
	query := "WITH group_page AS MATERIALIZED(SELECT item.id FROM work_items item WHERE item.label=?"
	values := []any{label}
	if after != nil {
		query += " AND(item.created_at,item.id)>(?,?)"
		values = append(values, after.Stamp, after.ID)
	}
	query += " ORDER BY item.created_at,item.id LIMIT ?) " + tx.operatorSummary() +
		" WHERE item.id IN(SELECT id FROM group_page) AND NOT EXISTS(SELECT 1 FROM executions later WHERE later.previous_id=execution.id)" +
		" ORDER BY item.created_at,item.id"
	values = append(values, limit)
	return tx.operatorRows(query, values)
}

func (tx *Tx) OperatorBrief(itemID string) (*string, *string, error) {
	var criteria, context *string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+tx.json("request_json", "acceptance_criteria")+","+tx.json("request_json", "context_links")+" FROM work_items WHERE id=?",
		itemID).Scan(&criteria, &context)
	return criteria, context, err
}

func (tx *Tx) OperatorDeadlines(nowMS int64, launchCutoff, closedCutoff, buildingCutoff string) (storage.OperatorDeadlines, error) {
	var result storage.OperatorDeadlines
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT
		(SELECT max(retry_at) FROM executions WHERE status NOT IN `+tx.terminalStatuses()+` AND retry_at<=?),
		(SELECT max(ready_since) FROM executions WHERE status NOT IN `+tx.terminalStatuses()+` AND ready_since<=?),
		(SELECT `+tx.aggregateText("max", "created_at")+` FROM writers WHERE ended_at IS NULL AND confirmed_at IS NULL AND created_at<=?),
		(SELECT `+tx.aggregateText("max", "updated_at")+` FROM executions WHERE status IN `+tx.terminalStatuses()+` AND updated_at<?),
		(SELECT `+tx.aggregateText("max", "building_requested_at")+` FROM writers WHERE ended_at IS NULL AND building=0 AND building_requested_at<=?)`,
		nowMS, nowMS, launchCutoff, closedCutoff, buildingCutoff).Scan(&result.Retry, &result.Ready, &result.Launch, &result.Closed, &result.Building)
	return result, err
}

func (tx *Tx) OperatorChangeToken() (string, error) {
	var result string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT token FROM operator_change").Scan(&result)
	return result, err
}

func (tx *Tx) OperatorOpenCounts() ([]storage.OperatorOpenCount, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT status,dependency_wait_json IS NOT NULL,`+operatorFinalizationStalled+`,
		`+tx.json("state_json", "stopping")+` IS NOT NULL OR `+tx.json("state_json", "pending_output")+` IS NOT NULL,
		coalesce(CASE WHEN status=`+tx.text("waiting_for_input")+` THEN `+tx.json("state_json", "wait", "trigger")+` END,`+tx.text("")+`),count(*)
		FROM executions AS execution WHERE status NOT IN `+tx.terminalStatuses()+` GROUP BY 1,2,3,4,5`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.OperatorOpenCount{}
	for rows.Next() {
		var row storage.OperatorOpenCount
		if err := rows.Scan(&row.Status, &row.Blocked, &row.FinalizationStalled, &row.Stopping, &row.WaitTrigger, &row.Count); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) verifiedNoChange(column string) string {
	return `coalesce(` + tx.json(column, "final_output", "verified_no_change") + `=` +
		tx.sql("1", tx.text("true")) + `, false)`
}

func (tx *Tx) OperatorClosedCounts(cutoff string) (map[string]int64, error) {
	outcome := `CASE WHEN outcome=` + tx.text("report_stored") + ` AND ` +
		tx.verifiedNoChange("state_json") + ` THEN ` + tx.text("no_change") + ` ELSE outcome END`
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT `+outcome+`,count(*) FROM executions
		WHERE status IN `+tx.terminalStatuses()+` AND updated_at>=? GROUP BY 1`, cutoff)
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

func (tx *Tx) OperatorOldestQueue(nowMS int64) (*int64, error) {
	var result *int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT min(ready_since) FROM executions
		WHERE status=`+tx.text("queued")+` AND dependency_wait_json IS NULL AND ready_since<=?`, nowMS).Scan(&result)
	return result, err
}

func (tx *Tx) OperatorRelatives(executionID string) (*string, *string, error) {
	var previous, next *string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT previous_id,
		(SELECT id FROM executions later WHERE later.previous_id=execution.id)
		FROM executions execution WHERE id=?`, executionID).Scan(&previous, &next)
	return previous, next, err
}

func (tx *Tx) OperatorPrerequisites(executionID string) ([]storage.OperatorPrerequisite, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT `+tx.json("block.value", "upstream_id")+`,
		coalesce((SELECT title FROM item_titles WHERE item_id=upstream.id ORDER BY revision DESC LIMIT 1),
			`+tx.json("upstream.request_json", "goal")+`),
		`+tx.json("block.value", "milestone")+`,`+tx.json("block.value", "reason")+`
		FROM executions execution `+tx.sql(`JOIN json_each(execution.dependency_wait_json) block`, `CROSS JOIN LATERAL
			(SELECT value::text AS value,key FROM json_array_elements(json_document(execution.dependency_wait_json))
				WITH ORDINALITY AS entry(value,key)) block`)+`
		JOIN work_items upstream ON upstream.id=`+tx.json("block.value", "upstream_id")+`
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

func (tx *Tx) OperatorQuestion(executionID string, version int64) (*string, error) {
	var question *string
	err := tx.conn.QueryRowContext(tx.ctx,
		`SELECT `+tx.json("details_json", "question")+` FROM transition_history WHERE execution_id=? AND version=`+
			tx.inputWaitVersion("?", "?"), executionID, executionID, version).Scan(&question)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return question, err
}

func (tx *Tx) OperatorEvents(executionID string, after *storage.OperatorEventCursor, limit int) ([]storage.OperatorEvent, error) {
	query := `WITH events AS(
		SELECT event.version,event.event,event.created_at,event.attempt_id,
		` + tx.json("event.state_json", "stage") + ` AS stage,` + tx.json("event.state_json", "status") + ` AS status,
		CASE WHEN ` + tx.json("prior.state_json", "stage") + `<>` + tx.json("event.state_json", "stage") + `
			THEN ` + tx.json("prior.state_json", "stage") + ` END AS from_stage,
		coalesce(` + tx.json("event.details_json", "reason") + `,
			CASE WHEN event.event=` + tx.text("reply") + ` THEN ` + tx.text("Answered by ") + `||coalesce(` + tx.json("event.details_json", "answered_by") + `,` + tx.text("owner") + `) END,
			` + tx.json("event.state_json", "wait", "reason") + `) AS reason,
		CASE WHEN event.event=` + tx.text("reply") + ` THEN coalesce(` + tx.json("event.details_json", "answered_by") + `,` + tx.text("owner") + `) END AS answered_by,
		event.details_json AS details,
		0 AS source,` + tx.sql("NULL", "NULL::bytea") + ` AS k1,` + tx.sql("NULL", "NULL::bytea") + ` AS k2,` + tx.sql("NULL", "NULL::bytea") + ` AS k3,` + tx.sql("0", "0::bigint") + ` AS ordinal
		FROM transition_history event LEFT JOIN transition_history prior
			ON prior.execution_id=event.execution_id AND prior.version=event.version-1 WHERE event.execution_id=?
		UNION ALL SELECT observation.version,` + tx.text("github_observation") + `,observation.observed_at,NULL,
			` + tx.json("observed.state_json", "stage") + `,` + tx.json("observed.state_json", "status") + `,NULL,
			coalesce(` + tx.text("Observed ") + `||` + tx.json("observation.observation_json", "pr", "url") + `||` + tx.text(" ") + `||
				` + tx.json("observation.observation_json", "pr", "state") + `||` + tx.text(" at ") + `||observation.head_sha,
				` + tx.text("Observed no PR for the item branch") + `),NULL,NULL,
			1,observation.pr_url,observation.head_sha,observation.digest,0
		FROM github_observations observation JOIN transition_history observed
			ON observed.execution_id=observation.execution_id AND observed.version=observation.version
		WHERE observation.execution_id=?
		UNION ALL SELECT result.version,` + tx.text("local_checks") + `,result.checked_at,NULL,
			` + tx.json("checked.state_json", "stage") + `,` + tx.json("checked.state_json", "status") + `,NULL,
			CASE WHEN json_array_length(` + tx.sql("result.failures_json", "json_document(result.failures_json)") + `)=0 THEN ` + tx.text("Local checks passed on ") + ` ELSE ` + tx.text("Local checks failed on ") + ` END||result.head_sha,
			NULL,NULL,2,result.head_sha,NULL,NULL,0 FROM local_check_results result JOIN transition_history checked
			ON checked.execution_id=result.execution_id AND checked.version=result.version WHERE result.execution_id=?
		UNION ALL SELECT action.version,` + tx.text("captain_action") + `,action.created_at,NULL,
			` + tx.json("acted.state_json", "stage") + `,` + tx.json("acted.state_json", "status") + `,NULL,
			` + tx.text("Captain ") + `||substr(action.captain_id,1,8)||` + tx.text(" ") + `||action.action||` + tx.text(": ") + `||action.reason,NULL,NULL,
			3,NULL,NULL,NULL,action.` + tx.ordinal() + `
		FROM captain_actions action JOIN transition_history acted
			ON acted.execution_id=action.execution_id AND acted.version=action.version WHERE action.execution_id=?)
		SELECT version,event,created_at,attempt_id,stage,status,from_stage,reason,answered_by,details FROM events`
	values := []any{executionID, executionID, executionID, executionID}
	if after != nil {
		query += " WHERE(events.version,events.created_at)<(?,?)"
		values = append(values, after.Version, after.Stamp)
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

func (tx *Tx) MusterWriters() ([]storage.MusterWriter, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT writer.id,writer.item_id,writer.execution_id,writer.captain_id,
		writer.state,writer.session_id,writer.session_url,writer.last_progress_at
		FROM writers writer JOIN executions execution ON execution.id=writer.execution_id
		WHERE writer.ended_at IS NULL AND writer.abandoned_at IS NULL AND execution.status NOT IN `+tx.terminalStatuses()+`
		ORDER BY writer.id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.MusterWriter{}
	for rows.Next() {
		var row storage.MusterWriter
		if err := rows.Scan(&row.ID, &row.ItemID, &row.ExecutionID, &row.CaptainID, &row.State,
			&row.SessionID, &row.SessionURL, &row.LastProgressAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) operatorFilterSQL(filter storage.OperatorFilter) (string, []any) {
	where, parameters := "", []any{}
	for _, entry := range []struct {
		column string
		value  *string
	}{
		{"item.repository_id", filter.Repository}, {"item.label", filter.Label},
		{"execution.status", filter.Status}, {"execution.stage", filter.Stage},
	} {
		if entry.value != nil {
			where += " AND " + entry.column + "=?"
			parameters = append(parameters, *entry.value)
		}
	}
	if filter.Outcome != nil {
		outcome := *filter.Outcome
		switch outcome {
		case "no_change":
			outcome = "report_stored"
			where += " AND " + tx.verifiedNoChange("execution.state_json")
		case "report_stored":
			where += " AND NOT " + tx.verifiedNoChange("execution.state_json")
		}
		where += " AND execution.outcome=?"
		parameters = append(parameters, outcome)
	}
	if filter.ClosedAfter != nil {
		recent := "execution.updated_at>?"
		parameters = append(parameters, *filter.ClosedAfter)
		if filter.DeploymentCheck != nil {
			// A recorded failure stays a candidate until it passes, however old it is.
			recent = `(` + recent + ` OR coalesce((SELECT ` + tx.json("observation.observation_json", "deployment", "state") +
				`=` + tx.text("failed") + ` AND ` + tx.json("observation.observation_json", "deployment", "check_name") +
				`=?` + latestOperatorObservation + `),false))`
			parameters = append(parameters, *filter.DeploymentCheck)
		}
		where += " AND " + recent
	}
	if filter.DeploymentCheck != nil {
		branch := tx.json("item.request_json", "target_branch")
		where += ` AND coalesce(nullif(` + branch + `,` + tx.text("") + `),?)=?
			AND NOT coalesce((SELECT ` + tx.json("observation.observation_json", "deployment", "state") +
			`=` + tx.text("deployed") + ` AND ` + tx.json("observation.observation_json", "deployment", "check_name") +
			`=?` + latestOperatorObservation + `),false)`
		parameters = append(parameters, *filter.DeploymentBranch, *filter.DeploymentBranch, *filter.DeploymentCheck)
	}
	if filter.PendingTerminalPR {
		primary := tx.json("execution.state_json", "primary_pr")
		where += ` AND execution.status IN (` + tx.text("failed") + `,` + tx.text("cancelled") + `)
			AND ` + primary + ` IS NOT NULL
			AND NOT EXISTS (` + tx.closedPRObservations("execution.id", primary) + `)`
	}
	if filter.PendingReadyPR {
		primary := tx.json("execution.state_json", "primary_pr")
		where += ` AND execution.outcome=` + tx.text("ready_for_check_in") + `
			AND execution.stage=` + tx.text("delivery") + `
			AND ` + primary + ` IS NOT NULL
			AND NOT coalesce(pr.url=` + primary + ` AND (pr.state=` + tx.text("closed") +
			` OR pr.merged=` + tx.sql("1", tx.text("true")) + `), false)`
	}
	if filter.ClosedView != "" {
		openHandoff := `coalesce(execution.outcome=` + tx.text("ready_for_check_in") + `
			AND pr.url=` + tx.json("execution.state_json", "primary_pr") + `
			AND pr.state=` + tx.text("open") + ` AND pr.merged=` + tx.sql("0", tx.text("false")) + `, false)`
		if filter.ClosedView == "recent" {
			where += " AND NOT " + openHandoff
			checkedIn := tx.text("checked_in")
			where += ` AND NOT EXISTS (SELECT 1 FROM executions delivered
				WHERE delivered.item_id=execution.item_id AND delivered.id<>execution.id
				AND delivered.outcome=` + checkedIn + `
				AND ` + tx.json("delivered.state_json", "target") + `=` + checkedIn + `
				AND ` + tx.json("delivered.state_json", "final_output", "merge_commit") + ` IS NOT NULL
				AND ` + tx.json("delivered.state_json", "final_output", "url") + `=` +
				tx.json("execution.state_json", "primary_pr") + `
				AND (execution.outcome<>` + checkedIn + ` OR
					` + tx.json("execution.state_json", "target") + `<>` + checkedIn + ` OR
					(delivered.updated_at,delivered.id)>(execution.updated_at,execution.id)))`
		} else {
			where += " AND " + openHandoff
		}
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
		where += tx.sql(` AND(instr(lower(json_extract(item.request_json,'$.goal')),lower(?))>0
			OR instr(lower(title.title),lower(?))>0 OR execution.item_id=? OR execution.id=? OR pr.url=? OR pr.number=?)`, ` AND(position(lower(convert_from(?,'UTF8') COLLATE "C") IN lower((item.request_json::json ->> 'goal') COLLATE "C"))>0
			OR position(lower(convert_from(?,'UTF8') COLLATE "C") IN lower(convert_from(title.title,'UTF8') COLLATE "C"))>0
			OR execution.item_id=? OR execution.id=? OR pr.url=?
			OR (json_typeof(json_document(pr.number))='number' AND convert_from(pr.number,'UTF8')::numeric=?))`)
		parameters = append(parameters, query, query, query, query, query, number)
	}
	return where, parameters
}
