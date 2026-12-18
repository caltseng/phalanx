package sqlstore

import "github.com/caltseng/phalanx/server/internal/storage"

func (tx *Tx) IssueClosureCandidates(repositoryID, after, claimedAfter string, limit int) ([]storage.IssueClosureCandidate, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT e.item_id,e.id FROM executions e JOIN work_items i ON i.id=e.item_id
		WHERE i.repository_id=? AND e.id>? AND e.outcome=`+tx.text("checked_in")+`
		AND `+tx.json("e.state_json", "target")+`=`+tx.text("checked_in")+`
		AND `+tx.json("e.state_json", "publication_mode")+`=`+tx.text("ready")+`
		AND `+tx.json("i.request_json", "source_issue", "repository")+` IS NOT NULL
		AND NOT EXISTS (SELECT 1 FROM transition_history h WHERE h.execution_id=e.id
			AND (h.event=`+tx.text("issue_closure")+` OR h.event=`+tx.text("issue_closure_claimed")+` AND h.created_at>?))
		ORDER BY e.id LIMIT ?`, repositoryID, after, claimedAfter, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	items := []storage.IssueClosureCandidate{}
	for rows.Next() {
		var row storage.IssueClosureCandidate
		if err := rows.Scan(&row.ItemID, &row.ExecutionID); err != nil {
			return nil, err
		}
		items = append(items, row)
	}
	return items, rows.Err()
}

func (tx *Tx) LatestIssueClosure(executionID string) (event, details, createdAt string, err error) {
	err = tx.conn.QueryRowContext(tx.ctx, `SELECT event,details_json,created_at FROM transition_history
		WHERE execution_id=? AND event IN (`+tx.text("issue_closure_claimed")+`,`+tx.text("issue_closure")+`)
		ORDER BY version DESC LIMIT 1`, executionID).Scan(&event, &details, &createdAt)
	if err == storage.ErrNotFound {
		err = nil
	}
	return
}
