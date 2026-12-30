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
		(`+tx.lower("o.pr_url")+`=`+tx.lower("?")+`
			AND `+tx.sql("json_extract(o.observation_json,'$.pr.merged')", "json_flag(o.observation_json::json #> '{pr,merged}')")+`)
		OR (`+tx.lower(tx.json("e.state_json", "final_output", "url"))+`=`+tx.lower("?")+`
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

func (tx *Tx) RepeatedReportRework(executionID, revision string, findings *string, rounds int) (bool, error) {
	var repeated int
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT count(*) FROM (
		SELECT `+tx.json("details_json", "report_revision")+` AS revision,
		       `+tx.json("details_json", "report_review_notes")+` AS findings
		FROM transition_history WHERE execution_id=? AND event=`+tx.text("result")+`
		AND `+tx.json("details_json", "stage")+`=`+tx.text("report_review")+`
		AND `+tx.json("details_json", "outcome")+`=`+tx.text("changes_required")+`
		AND version>coalesce((SELECT max(version) FROM transition_history WHERE execution_id=? AND event=`+tx.text("reply")+`),0)
		ORDER BY version DESC LIMIT ?
	) AS recent WHERE revision=? AND findings IS NOT DISTINCT FROM ?`,
		executionID, executionID, rounds, revision, findings).Scan(&repeated)
	return repeated == rounds, err
}
