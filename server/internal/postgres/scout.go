package postgres

import (
	"database/sql"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) ScoutConfiguration() (value0 storage.ScoutConfiguration, storageErr error) {
	defer translateError(&storageErr)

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
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) LatestScoutPass() (value0 *storage.ScoutPass, storageErr error) {
	defer translateError(&storageErr)

	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes ORDER BY insertion_order DESC LIMIT 1"))
}

func (tx *Tx) OpenScoutPass() (value0 *storage.ScoutPass, storageErr error) {
	defer translateError(&storageErr)

	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes WHERE completed_at IS NULL"))
}

func (tx *Tx) ScoutPass(id string) (value0 *storage.ScoutPass, storageErr error) {
	defer translateError(&storageErr)

	return scanScoutPass(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+scoutPassColumns+" FROM issue_scout_passes WHERE id=?", id))
}

func (tx *Tx) ConfigureScout(enabled bool, cadence int64, author string, authorID int64, repositories, now string, preservePass bool) (storageErr error) {
	defer translateError(&storageErr)

	if preservePass {
		_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_settings SET cadence_minutes=?,
			revision=revision+1,changed_by=bytes('owner'),updated_at=? WHERE id=1`, cadence, now)
		return err
	}
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_settings SET enabled=?,cadence_minutes=?,author_login=?,
		author_id=?,repositories_json=?,revision=revision+1,due_at=?,changed_by=bytes('owner'),updated_at=? WHERE id=1`,
		enabled, cadence, author, authorID, repositories, now, now)
	if err != nil {
		return err
	}
	_, err = tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET state=bytes('superseded'),completed_at=?,
		claim_id=NULL,lease_until=NULL WHERE completed_at IS NULL`, now)
	return err
}

func (tx *Tx) ScoutSourceCounts(repositories string) (value0 map[string]int64, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT state,count(*) FROM issue_sources
		WHERE repository_id IN (SELECT json_string_bytes(value) FROM json_array_elements(json_document(?::bytea))) GROUP BY state`, repositories)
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

func (tx *Tx) InsertScoutPass(id string, revision int64, now string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO issue_scout_passes
		(id,revision,state,repository_index,page,started_at) VALUES (?,?,bytes('running'),0,1,?)`, id, revision, now)
	return err
}

func (tx *Tx) ExpiredScoutPage(id string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE issue_scout_passes SET failure_kind=bytes('api'),failures=failures+1 WHERE id=?", id)
	return err
}

func (tx *Tx) ClaimScoutPage(id, claimID, captainID, lease string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET claim_id=?,captain_id=?,lease_until=?,
		state=bytes('running'),retry_at=NULL WHERE id=?`, claimID, captainID, lease, id)
	return err
}

func scanScoutSource(row scanner) (*storage.ScoutSource, error) {
	var result storage.ScoutSource
	err := row.Scan(&result.RepositoryID, &result.Number, &result.URL, &result.AuthorLogin, &result.AuthorID,
		&result.Fingerprint, &result.IssueState, &result.State, &result.Reason, &result.ItemID, &result.Decision,
		&result.DecidedBy, &result.DecidedAt, &result.ObservedBy, &result.ObservedAt, &result.ResumeTrigger)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) ScoutSource(repositoryID string, number int64) (value0 *storage.ScoutSource, storageErr error) {
	defer translateError(&storageErr)

	return scanScoutSource(tx.conn.QueryRowContext(tx.ctx,
		`SELECT repository_id,number,url,author_login,author_id,fingerprint,issue_state,state,reason,item_id,
			decision,decided_by,decided_at,observed_by,observed_at,resume_trigger
			FROM issue_sources WHERE repository_id=? AND number=?`, repositoryID, number))
}

func (tx *Tx) ScoutIntakeItem(key, repositoryID string) (value0 *string, storageErr error) {
	defer translateError(&storageErr)

	var id string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT json_bytes(receipt.response_json,'id')
		FROM request_receipts AS receipt JOIN work_items AS item ON item.id=json_bytes(receipt.response_json,'id')
		WHERE receipt.scope=bytes('intake') AND receipt.idempotency_key=? AND item.repository_id=?`, key, repositoryID).Scan(&id)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	return &id, err
}

func (tx *Tx) HistoricalIssueItems(repositoryID, url string) (value0 []storage.HistoricalIssueItem, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT id,request_json FROM work_items
		WHERE repository_id=? AND position(? IN ascii_lower(request_json))>0 ORDER BY created_at,id`, repositoryID, url)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.HistoricalIssueItem{}
	for rows.Next() {
		var row storage.HistoricalIssueItem
		if err := rows.Scan(&row.ID, &row.Request); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) RecordScoutSource(source storage.ScoutSource) (storageErr error) {
	defer translateError(&storageErr)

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

func (tx *Tx) CompleteScoutPage(id string, repositoryIndex, page int64, counts, state string, completedAt *string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET repository_index=?,page=?,counts_json=?,
		claim_id=NULL,lease_until=NULL,failure_kind=NULL,failure_status=NULL,state=?,completed_at=? WHERE id=?`,
		repositoryIndex, page, counts, state, completedAt, id)
	return err
}

func (tx *Tx) ScoutApprovalDuringPass(startedAt string) (value0 bool, storageErr error) {
	defer translateError(&storageErr)

	var result bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS(SELECT 1 FROM issue_scout_decisions
		WHERE decision=bytes('approved') AND decided_at>=?)`, startedAt).Scan(&result)
	return result, err
}

func (tx *Tx) ScoutDueAt(due string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE issue_scout_settings SET due_at=? WHERE id=1", due)
	return err
}

func (tx *Tx) ScoutFailure(id, kind string, status *int64, retry string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE issue_scout_passes SET state=bytes('failed'),failure_kind=?,failure_status=?,
		failures=failures+1,retry_at=?,claim_id=NULL,lease_until=NULL WHERE id=?`, kind, status, retry, id)
	return err
}

func (tx *Tx) ScoutDecision(repositoryID string, number int64, fingerprint, decision, now string) (storageErr error) {
	defer translateError(&storageErr)

	_, err := tx.conn.ExecContext(tx.ctx, "INSERT INTO issue_scout_decisions (repository_id,number,fingerprint,decision,decided_by,decided_at) VALUES (?,?,?,?,bytes('owner'),?)",
		repositoryID, number, fingerprint, decision, now)
	if err != nil {
		return err
	}
	state := "skipped"
	if decision == "approved" {
		state = "approved"
	}
	_, err = tx.conn.ExecContext(tx.ctx, `UPDATE issue_sources SET decision=?,decided_by=bytes('owner'),decided_at=?,
		state=?,reason=?,resume_trigger=bytes('Next Captain wake re-fetches the issue before intake')
		WHERE repository_id=? AND number=?`, decision, now, state, "Owner "+decision, repositoryID, number)
	return err
}

func (tx *Tx) ScoutNeedsOwner(repositories string, limit int) (value0 []map[string]any, storageErr error) {
	defer translateError(&storageErr)

	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT repository_id,number,url,author_login,author_id,fingerprint,reason,
		decision,decided_by,decided_at,observed_at,resume_trigger FROM issue_sources WHERE state=bytes('needs_owner')
		AND repository_id IN(SELECT json_string_bytes(value) FROM json_array_elements(json_document(?::bytea)))
		ORDER BY observed_at,repository_id,number LIMIT ?`,
		repositories, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []map[string]any{}
	for rows.Next() {
		var repositoryID, url, fingerprint, reason, observed, trigger string
		var number int64
		var author, decision, decidedBy, decidedAt *string
		var authorID *int64
		if err := rows.Scan(&repositoryID, &number, &url, &author, &authorID, &fingerprint, &reason,
			&decision, &decidedBy, &decidedAt, &observed, &trigger); err != nil {
			return nil, err
		}
		result = append(result, map[string]any{"repository_id": repositoryID, "number": number, "url": url,
			"author_login": author, "author_id": authorID, "fingerprint": fingerprint, "reason": reason, "decision": decision,
			"decided_by": decidedBy, "decided_at": decidedAt, "observed_at": observed, "resume_trigger": trigger})
	}
	return result, rows.Err()
}
