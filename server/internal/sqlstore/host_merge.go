package sqlstore

import "github.com/caltseng/phalanx/server/internal/storage"

const mergeAuthorizationColumns = `id,scope,subject,head,granted_by,granted_at,withdrawn_by,withdrawn_at`

func scanMergeAuthorization(row scanner) (storage.MergeAuthorization, error) {
	var result storage.MergeAuthorization
	err := row.Scan(&result.ID, &result.Scope, &result.Subject, &result.Head, &result.GrantedBy, &result.GrantedAt,
		&result.WithdrawnBy, &result.WithdrawnAt)
	return result, err
}

func (tx *Tx) MergeAuthorization(id string) (*storage.MergeAuthorization, error) {
	result, err := scanMergeAuthorization(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+mergeAuthorizationColumns+" FROM merge_authorizations WHERE id=?", id))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) ActiveMergeAuthorization(scope, subject string) (*storage.MergeAuthorization, error) {
	result, err := scanMergeAuthorization(tx.conn.QueryRowContext(tx.ctx,
		"SELECT "+mergeAuthorizationColumns+" FROM merge_authorizations WHERE scope=? AND subject=? AND withdrawn_at IS NULL",
		scope, subject))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) MergeAuthorizations(limit int) ([]storage.MergeAuthorization, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT "+mergeAuthorizationColumns+` FROM merge_authorizations
		ORDER BY CASE WHEN withdrawn_at IS NULL THEN 0 ELSE 1 END, granted_at DESC, id LIMIT ?`, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.MergeAuthorization{}
	for rows.Next() {
		row, err := scanMergeAuthorization(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) InsertMergeAuthorization(row storage.MergeAuthorization) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO merge_authorizations (id,scope,subject,head,granted_by,granted_at)
		VALUES (?,?,?,?,?,?)`, row.ID, row.Scope, row.Subject, row.Head, row.GrantedBy, row.GrantedAt)
	return err
}

func (tx *Tx) WithdrawMergeAuthorization(id, by, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE merge_authorizations SET withdrawn_by=?, withdrawn_at=?
		WHERE id=? AND withdrawn_at IS NULL`, by, now, id)
	return err
}

const mergeRequestSelect = `SELECT request.id,request.execution_id,execution.item_id,request.pr_url,request.head,request.status,
	request.authorization_id,request.captain_id,request.merge_commit,request.reason,request.requested_at,request.updated_at
	FROM merge_requests AS request JOIN executions AS execution ON execution.id=request.execution_id `

func scanMergeRequest(row scanner) (storage.MergeRequest, error) {
	var result storage.MergeRequest
	err := row.Scan(&result.ID, &result.ExecutionID, &result.ItemID, &result.PRURL, &result.Head, &result.Status,
		&result.AuthorizationID, &result.CaptainID, &result.MergeCommit, &result.Reason, &result.RequestedAt, &result.UpdatedAt)
	return result, err
}

func (tx *Tx) MergeRequest(id string) (*storage.MergeRequest, error) {
	result, err := scanMergeRequest(tx.conn.QueryRowContext(tx.ctx, mergeRequestSelect+"WHERE request.id=?", id))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) LatestMergeRequest(executionID string) (*storage.MergeRequest, error) {
	result, err := scanMergeRequest(tx.conn.QueryRowContext(tx.ctx, mergeRequestSelect+`WHERE request.execution_id=?
		ORDER BY request.requested_at DESC, request.updated_at DESC, request.id DESC LIMIT 1`, executionID))
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

// OpenMergeRequests lists unanswered requests, of one execution or, when it is empty, of all. A started
// request outlives its execution: observing the merge can complete the work before the host records it.
func (tx *Tx) OpenMergeRequests(executionID string) ([]storage.MergeRequest, error) {
	query, args := mergeRequestSelect+`WHERE (request.status=`+tx.text("started")+` OR
		request.status=`+tx.text("requested")+` AND execution.status NOT IN `+tx.terminalStatuses()+`)`, []any{}
	if executionID != "" {
		query, args = query+" AND request.execution_id=?", append(args, executionID)
	}
	rows, err := tx.conn.QueryContext(tx.ctx, query+" ORDER BY request.requested_at, request.id", args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.MergeRequest{}
	for rows.Next() {
		row, err := scanMergeRequest(rows)
		if err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) InsertMergeRequest(row storage.MergeRequest) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO merge_requests (id,execution_id,pr_url,head,status,requested_at,updated_at)
		VALUES (?,?,?,?,?,?,?)`, row.ID, row.ExecutionID, row.PRURL, row.Head, row.Status, row.RequestedAt, row.UpdatedAt)
	return err
}

func (tx *Tx) UpdateMergeRequest(row storage.MergeRequest) error {
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE merge_requests SET status=?, authorization_id=?, captain_id=?,
		merge_commit=?, reason=?, updated_at=? WHERE id=?`, row.Status, row.AuthorizationID, row.CaptainID,
		row.MergeCommit, row.Reason, row.UpdatedAt, row.ID)
	return err
}
