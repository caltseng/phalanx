package sqlstore

func (tx *Tx) InsertDraft(executionID, revision, markdown string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		`INSERT INTO report_drafts (execution_id,revision,markdown) VALUES (?,?,?) ON CONFLICT DO NOTHING`, executionID, revision, markdown)
	return err
}

func (tx *Tx) DraftExists(executionID, revision string) (bool, error) {
	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT EXISTS (SELECT 1 FROM report_drafts WHERE execution_id=? AND revision=?)", executionID, revision).Scan(&exists)
	return exists, err
}

func (tx *Tx) PreviousMergedPR(itemID, executionID, url string) (bool, error) {
	var exists bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM executions e
		LEFT JOIN github_observations o ON o.execution_id=e.id
		WHERE e.item_id=? AND e.id<>? AND (
		(`+tx.sql("lower", "ascii_lower")+`(o.pr_url)=`+tx.sql("lower", "ascii_lower")+`(?)
			AND `+tx.sql("json_extract(o.observation_json,'$.pr.merged')", "json_flag(json_raw(o.observation_json,'pr','merged'))")+`)
		OR (`+tx.sql("lower", "ascii_lower")+`(`+tx.json("e.state_json", "final_output", "url")+`)=`+tx.sql("lower", "ascii_lower")+`(?)
			AND `+tx.json("e.state_json", "final_output", "merge_commit")+` IS NOT NULL)))`,
		itemID, executionID, url, url).Scan(&exists)
	return exists, err
}

func (tx *Tx) ReworkCounts(executionID, findings string) (int64, int64, error) {
	var total, repeated int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT count(*),
		count(*) FILTER (WHERE `+tx.json("state_json", "findings")+`=?)
		FROM transition_history WHERE execution_id=? AND event=`+tx.text("result")+`
		AND `+tx.json("state_json", "stage")+`=`+tx.text("development")+`
		AND `+tx.json("details_json", "stage")+`=`+tx.text("self_review")+`
		AND version>coalesce((SELECT max(version) FROM transition_history WHERE execution_id=? AND event=`+tx.text("reply")+`),0)`,
		findings, executionID, executionID).Scan(&total, &repeated)
	return total, repeated, err
}
