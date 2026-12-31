package sqlstore

import (
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) issueClosurePage() string {
	return `SELECT i.repository_id,e.item_id,e.id AS execution_id FROM executions e JOIN work_items i ON i.id=e.item_id
		WHERE i.repository_id=? AND e.id>? AND e.outcome=` + tx.text("checked_in") + `
		AND ` + tx.json("e.state_json", "target") + `=` + tx.text("checked_in") + `
		AND ` + tx.json("e.state_json", "publication_mode") + `=` + tx.text("ready") + `
		AND ` + tx.json("i.request_json", "source_issue", "repository") + ` IS NOT NULL
		AND NOT EXISTS (SELECT 1 FROM transition_history h WHERE h.execution_id=e.id
			AND (h.event=` + tx.text("issue_closure") + ` OR h.event=` + tx.text("issue_closure_claimed") + ` AND h.created_at>?))
		ORDER BY e.id LIMIT ?`
}

func (tx *Tx) IssueClosureCandidates(repositoryID, after, claimedAfter string, limit int) ([]storage.IssueClosureCandidate, error) {
	pages, err := tx.issueClosurePages([]string{repositoryID}, after, claimedAfter, limit)
	return pages[repositoryID], err
}

func (tx *Tx) IssueClosureFirstPages(repositoryIDs []string, claimedAfter string, limit int) (map[string][]storage.IssueClosureCandidate, error) {
	return tx.issueClosurePages(repositoryIDs, "", claimedAfter, limit)
}

func (tx *Tx) issueClosurePages(repositoryIDs []string, after, claimedAfter string, limit int) (map[string][]storage.IssueClosureCandidate, error) {
	pages := make(map[string][]storage.IssueClosureCandidate, len(repositoryIDs))
	queries := make([]string, 0, len(repositoryIDs))
	args := make([]any, 0, 4*len(repositoryIDs))
	for _, repositoryID := range repositoryIDs {
		pages[repositoryID] = []storage.IssueClosureCandidate{}
		queries = append(queries, "SELECT * FROM ("+tx.issueClosurePage()+") AS page")
		args = append(args, repositoryID, after, claimedAfter, limit)
	}
	// Push the limit into each branch so one busy repository cannot consume another's page.
	query := strings.Join(queries, " UNION ALL ") + " ORDER BY repository_id,execution_id"
	if len(queries) == 1 {
		query = tx.issueClosurePage()
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var repositoryID string
		var row storage.IssueClosureCandidate
		if err := rows.Scan(&repositoryID, &row.ItemID, &row.ExecutionID); err != nil {
			return nil, err
		}
		pages[repositoryID] = append(pages[repositoryID], row)
	}
	return pages, rows.Err()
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
