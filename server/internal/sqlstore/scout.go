package sqlstore

import (
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) ScoutConfiguration() (storage.ScoutConfiguration, error) {
	var result storage.ScoutConfiguration
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT id,revision,enabled,cadence_minutes,author_login,author_id,
		repositories_json,due_at,changed_by,updated_at FROM issue_scout_settings WHERE id=1`).
		Scan(&result.ID, &result.Revision, &result.Enabled, &result.CadenceMinutes, &result.AuthorLogin,
			&result.AuthorID, &result.RepositoriesJSON, &result.DueAt, &result.ChangedBy, &result.UpdatedAt)
	return result, err
}

const scoutPassColumns = `id,revision,state,repository_index,page,started_at,completed_at,claim_id,
	captain_id,lease_until,retry_at,failure_kind,failure_status,failures,counts_json`

func scanScoutPass(row scanner) (*storage.ScoutPass, error) {
	var result storage.ScoutPass
	err := row.Scan(&result.ID, &result.Revision, &result.State, &result.RepositoryIndex, &result.Page,
		&result.StartedAt, &result.CompletedAt, &result.ClaimID, &result.CaptainID, &result.LeaseUntil,
		&result.RetryAt, &result.FailureKind, &result.FailureStatus, &result.Failures, &result.CountsJSON)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) LatestScoutPass() (*storage.ScoutPass, error) {
	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes ORDER BY "+tx.ordinal()+" DESC LIMIT 1"))
}

func (tx *Tx) LastCompletedScoutAt() (*string, error) {
	var completedAt *string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT completed_at FROM issue_scout_passes WHERE state="+
		tx.text("completed")+" ORDER BY "+tx.ordinal()+" DESC LIMIT 1").Scan(&completedAt)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return completedAt, err
}

func (tx *Tx) OpenScoutPass() (*storage.ScoutPass, error) {
	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes WHERE completed_at IS NULL"))
}

func (tx *Tx) ScoutPass(id string) (*storage.ScoutPass, error) {
	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes WHERE id=?", id))
}

func (tx *Tx) ConfigureScout(enabled bool, cadence int64, author string, authorID int64, repositories, changedBy, now string, preservePass, resetCursors bool) error {
	if preservePass {
		_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_settings SET cadence_minutes=?,
			revision=revision+1,changed_by=?,updated_at=? WHERE id=1`, cadence, changedBy, now)
		return err
	}
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_settings SET enabled=?,cadence_minutes=?,author_login=?,
		author_id=?,repositories_json=?,revision=revision+1,due_at=?,changed_by=?,updated_at=? WHERE id=1`,
		enabled, cadence, author, authorID, repositories, now, changedBy, now)
	if err != nil {
		return err
	}
	// Rows can move between pages before the next pass, so a kept cursor restarts at its first page.
	cursors := "UPDATE issue_scout_cursors SET page=1"
	if resetCursors {
		cursors = "DELETE FROM issue_scout_cursors"
	}
	if _, err := tx.conn.ExecContext(tx.ctx, cursors); err != nil {
		return err
	}
	_, err = tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET state=`+tx.text("superseded")+`,completed_at=?,
		claim_id=NULL,lease_until=NULL WHERE completed_at IS NULL`, now)
	return err
}

func (tx *Tx) ScoutSourceCounts(repositories string) (map[string]int64, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT state,count(*) FROM issue_sources
		WHERE repository_id IN (`+tx.jsonStrings()+`) GROUP BY state`, repositories)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string]int64{}
	for rows.Next() {
		var state string
		var count int64
		if err := rows.Scan(&state, &count); err != nil {
			return nil, err
		}
		result[state] = count
	}
	return result, rows.Err()
}

func (tx *Tx) InsertScoutPass(id string, revision int64, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO issue_scout_passes
		(id,revision,state,repository_index,page,started_at) VALUES (?,?,`+tx.text("running")+`,0,1,?)`, id, revision, now)
	return err
}

func (tx *Tx) ExpiredScoutPage(id string) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		`UPDATE issue_scout_passes SET failure_kind=`+tx.text("api")+`,failures=failures+1 WHERE id=?`, id)
	return err
}

func (tx *Tx) ClaimScoutPage(id string, page int64, claimID, captainID, lease string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET page=?,claim_id=?,captain_id=?,lease_until=?,
		state=`+tx.text("running")+`,retry_at=NULL WHERE id=?`, page, claimID, captainID, lease, id)
	return err
}

func (tx *Tx) ScoutCursor(repositoryID string) (*storage.ScoutCursor, error) {
	var result storage.ScoutCursor
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT since,page FROM issue_scout_cursors WHERE repository_id=?", repositoryID).
		Scan(&result.Since, &result.Page)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) SetScoutCursor(repositoryID, since string, page int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO issue_scout_cursors (repository_id,since,page) VALUES (?,?,?)
		ON CONFLICT(repository_id) DO UPDATE SET since=excluded.since,page=excluded.page`, repositoryID, since, page)
	return err
}

func (tx *Tx) ScoutApproved(repositoryID string, limit int) ([]int64, error) {
	return tx.scoutNumbers(`SELECT number FROM issue_sources WHERE state=`+tx.text("approved")+`
		AND repository_id=? ORDER BY number LIMIT ?`, repositoryID, limit)
}

func (tx *Tx) ScoutUnlinked(repositoryID string) ([]int64, error) {
	return tx.scoutNumbers(`SELECT number FROM issue_sources WHERE repository_id=? AND item_id IS NULL
		AND issue_state=`+tx.text("open")+` AND (decision IS NULL OR decision<>`+tx.text("declined")+`) ORDER BY number`, repositoryID)
}

func (tx *Tx) scoutNumbers(query string, args ...any) ([]int64, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []int64{}
	for rows.Next() {
		var number int64
		if err := rows.Scan(&number); err != nil {
			return nil, err
		}
		result = append(result, number)
	}
	return result, rows.Err()
}

func scanScoutSource(row scanner) (*storage.ScoutSource, error) {
	var result storage.ScoutSource
	err := row.Scan(&result.RepositoryID, &result.Number, &result.URL, &result.AuthorLogin, &result.AuthorID,
		&result.Fingerprint, &result.IssueState, &result.State, &result.Reason, &result.ItemID, &result.Decision,
		&result.DecidedBy, &result.DecidedAt, &result.ObservedBy, &result.ObservedAt, &result.ResumeTrigger)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) ScoutSource(repositoryID string, number int64) (*storage.ScoutSource, error) {
	return scanScoutSource(tx.conn.QueryRowContext(tx.ctx,
		`SELECT repository_id,number,url,author_login,author_id,fingerprint,issue_state,state,reason,item_id,
			decision,decided_by,decided_at,observed_by,observed_at,resume_trigger
			FROM issue_sources WHERE repository_id=? AND number=?`, repositoryID, number))
}

func (tx *Tx) ScoutIntakeItem(key, repositoryID string) (*string, error) {
	var id string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT `+tx.json("receipt.response_json", "id")+`
		FROM request_receipts AS receipt JOIN work_items AS item ON item.id=`+tx.json("receipt.response_json", "id")+`
		WHERE receipt.scope=`+tx.text("intake")+` AND receipt.idempotency_key=? AND item.repository_id=?`, key, repositoryID).Scan(&id)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &id, err
}

func (tx *Tx) ScoutIntakeItems(keys, repositoryID string) (map[string]string, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT receipt.idempotency_key,item.id
		FROM request_receipts AS receipt JOIN work_items AS item ON item.id=`+tx.json("receipt.response_json", "id")+`
		WHERE receipt.scope=`+tx.text("intake")+` AND receipt.idempotency_key IN (`+tx.jsonStrings()+`) AND item.repository_id=?`,
		keys, repositoryID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string]string{}
	for rows.Next() {
		var key, id string
		if err := rows.Scan(&key, &id); err != nil {
			return nil, err
		}
		result[key] = id
	}
	return result, rows.Err()
}

// HistoricalIssueItems returns, by issue number and oldest first, the items whose stored request
// names an issue of the GitHub repository. It reads the history once, whatever the number of issues.
func (tx *Tx) HistoricalIssueItems(repositoryID, repository string) (map[string][]storage.HistoricalIssueItem, error) {
	name := strings.ToLower(repository)
	// Requests are stored as canonical JSON: ASCII only, with quotes inside a string escaped.
	url, source := "https://github.com/"+name+"/issues/", `,"repository":"`+name+`"}`
	named, err := regexp.Compile(regexp.QuoteMeta(url) + `([0-9]+)|"source_issue":\{"number":([0-9]+)` + regexp.QuoteMeta(source))
	if err != nil {
		return nil, err
	}
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT id,request_json FROM work_items
		WHERE repository_id=? AND (`+tx.sql(`instr(lower(request_json),?)>0 OR instr(lower(request_json),?)>0`,
		`position(convert_from(?,'UTF8') IN lower(request_json COLLATE "C"))>0 OR position(convert_from(?,'UTF8') IN lower(request_json COLLATE "C"))>0`)+`)
		ORDER BY created_at,id`, repositoryID, url, source)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := map[string][]storage.HistoricalIssueItem{}
	for rows.Next() {
		var row storage.HistoricalIssueItem
		if err := rows.Scan(&row.ID, &row.Request); err != nil {
			return nil, err
		}
		for _, match := range named.FindAllStringSubmatch(strings.ToLower(row.Request), -1) {
			number := match[1] + match[2]
			if items := result[number]; len(items) == 0 || items[len(items)-1].ID != row.ID {
				result[number] = append(items, row)
			}
		}
	}
	return result, rows.Err()
}

// ScoutImports lists imported issues whose linked item names a different source issue or none.
func (tx *Tx) ScoutImports() ([]storage.ScoutImport, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT source.repository_id,source.number,source.url,item.id,item.request_json
		FROM issue_sources AS source JOIN work_items AS item ON item.id=source.item_id
		WHERE source.state=`+tx.text("imported")+` AND `+tx.sql(
		`json_extract(item.request_json,'$.source_issue.number') IS NOT source.number`,
		`(item.request_json::json #>> '{source_issue,number}')::bigint IS DISTINCT FROM source.number`)+`
		ORDER BY source.repository_id,source.number`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ScoutImport{}
	for rows.Next() {
		var row storage.ScoutImport
		if err := rows.Scan(&row.RepositoryID, &row.Number, &row.URL, &row.ItemID, &row.Request); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) RecordScoutSource(source storage.ScoutSource) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO issue_sources (repository_id,number,url,author_login,author_id,fingerprint,issue_state,state,reason,item_id,decision,decided_by,decided_at,observed_by,observed_at,resume_trigger) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
		ON CONFLICT(repository_id,number) DO UPDATE SET author_login=excluded.author_login,author_id=excluded.author_id,
		fingerprint=excluded.fingerprint,issue_state=excluded.issue_state,state=excluded.state,reason=excluded.reason,
		item_id=excluded.item_id,decision=excluded.decision,decided_by=excluded.decided_by,decided_at=excluded.decided_at,
		observed_by=excluded.observed_by,observed_at=excluded.observed_at,resume_trigger=excluded.resume_trigger`,
		source.RepositoryID, source.Number, source.URL, source.AuthorLogin, source.AuthorID, source.Fingerprint,
		source.IssueState, source.State, source.Reason, source.ItemID, source.Decision, source.DecidedBy,
		source.DecidedAt, source.ObservedBy, source.ObservedAt, source.ResumeTrigger)
	return err
}

func (tx *Tx) CompleteScoutPage(id string, repositoryIndex, page int64, counts, state string, completedAt *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET repository_index=?,page=?,counts_json=?,
		claim_id=NULL,lease_until=NULL,retry_at=NULL,failure_kind=NULL,failure_status=NULL,state=?,completed_at=? WHERE id=?`,
		repositoryIndex, page, counts, state, completedAt, id)
	return err
}

func (tx *Tx) ScoutApprovalDuringPass(startedAt string) (bool, error) {
	var result bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS(SELECT 1 FROM issue_scout_decisions
		WHERE decision=`+tx.text("approved")+` AND decided_at>=?)`, startedAt).Scan(&result)
	return result, err
}

func (tx *Tx) ScoutDueAt(due string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE issue_scout_settings SET due_at=? WHERE id=1", due)
	return err
}

func (tx *Tx) ScoutFailure(id, kind string, status *int64, retry string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET state=`+tx.text("failed")+`,failure_kind=?,failure_status=?,
		failures=failures+1,retry_at=?,claim_id=NULL,lease_until=NULL WHERE id=?`, kind, status, retry, id)
	return err
}

func (tx *Tx) ScoutDecision(repositoryID string, number int64, fingerprint, decision, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO issue_scout_decisions (repository_id,number,fingerprint,decision,decided_by,decided_at) VALUES (?,?,?,?,`+tx.text("owner")+`,?)`,
		repositoryID, number, fingerprint, decision, now)
	if err != nil {
		return err
	}
	state := "skipped"
	if decision == "approved" {
		state = "approved"
	}
	_, err = tx.conn.ExecContext(tx.ctx, `UPDATE issue_sources SET decision=?,decided_by=`+tx.text("owner")+`,decided_at=?,
		state=?,reason=?,resume_trigger=`+tx.text("Next Captain wake re-fetches the issue before intake")+`
		WHERE repository_id=? AND number=?`, decision, now, state, "Owner "+decision, repositoryID, number)
	return err
}

func (tx *Tx) ScoutNeedsOwner(repositories string, limit int) ([]storage.ScoutNeed, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT repository_id,number,url,author_login,author_id,fingerprint,reason,
		decision,decided_by,decided_at,observed_at,resume_trigger FROM issue_sources WHERE state=`+tx.text("needs_owner")+`
		AND repository_id IN(`+tx.jsonStrings()+`) ORDER BY observed_at,repository_id,number LIMIT ?`,
		repositories, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.ScoutNeed{}
	for rows.Next() {
		var row storage.ScoutNeed
		if err := rows.Scan(&row.RepositoryID, &row.Number, &row.URL, &row.AuthorLogin, &row.AuthorID, &row.Fingerprint,
			&row.Reason, &row.Decision, &row.DecidedBy, &row.DecidedAt, &row.ObservedAt, &row.ResumeTrigger); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}
