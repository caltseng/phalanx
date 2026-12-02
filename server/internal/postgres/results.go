package postgres

func (tx *Tx) InsertDraft(executionID, revision, markdown string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx,
		"INSERT INTO report_drafts (execution_id,revision,markdown) VALUES (?,?,?) ON CONFLICT DO NOTHING", executionID, revision, markdown)
	return err
}

func (tx *Tx) DraftExists(executionID, revision string) (value0 bool, storageErr error) {
	defer translateError(&storageErr)

	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT EXISTS (SELECT 1 FROM report_drafts WHERE execution_id=? AND revision=?)", executionID, revision).Scan(&exists)
	return exists, err
}

func (tx *Tx) PreviousMergedPR(itemID, executionID, url string) (value0 bool, storageErr error) {
	defer translateError(&storageErr)

	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM executions e
		LEFT JOIN github_observations o ON o.execution_id=e.id
		WHERE e.item_id=? AND e.id<>? AND (
		(ascii_lower(o.pr_url)=ascii_lower(?) AND json_flag(json_raw(o.observation_json,'pr','merged')))
		OR (ascii_lower(json_bytes(e.state_json,'final_output','url'))=ascii_lower(?)
			AND json_bytes(e.state_json,'final_output','merge_commit') IS NOT NULL)))`,
		itemID, executionID, url, url).Scan(&exists)
	return exists, err
}

func (tx *Tx) ReworkCounts(executionID, findings string) (value0 int64, value1 int64, storageErr error) {
	defer translateError(&storageErr)

	var total, repeated int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT count(*),
		count(*) FILTER (WHERE json_bytes(state_json,'findings')=?)
		FROM transition_history WHERE execution_id=? AND event=bytes('result')
		AND json_bytes(state_json,'stage')=bytes('development')
		AND json_bytes(details_json,'stage')=bytes('self_review')
		AND version>coalesce((SELECT max(version) FROM transition_history WHERE execution_id=? AND event=bytes('reply')),0)`,
		findings, executionID, executionID).Scan(&total, &repeated)
	return total, repeated, err
}
