package sqlstore

import (
	"encoding/json"
	"fmt"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) Repository(id string) (storage.Repository, error) {
	var result storage.Repository
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT id, remote, created_at FROM repositories WHERE id=?", id).Scan(&result.ID, &result.Remote, &result.CreatedAt)
	return result, err
}

func (tx *Tx) Register(id, remote, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO repositories (id,remote,created_at)
		SELECT ?,?,? WHERE NOT EXISTS(SELECT 1 FROM repositories WHERE id=? OR remote=?)`,
		id, remote, now, id, remote)
	return err
}

func (tx *Tx) Repositories() ([]storage.Repository, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT id, remote, created_at FROM repositories ORDER BY id")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.Repository{}
	for rows.Next() {
		var row storage.Repository
		if err := rows.Scan(&row.ID, &row.Remote, &row.CreatedAt); err != nil {
			return nil, err
		}
		result = append(result, row)
	}
	return result, rows.Err()
}

func (tx *Tx) Receipt(scope, key string) (storage.Receipt, error) {
	var result storage.Receipt
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT request_digest, response_json FROM request_receipts WHERE scope=? AND idempotency_key=?", scope, key).Scan(&result.Digest, &result.Response)
	return result, err
}

func (tx *Tx) SaveReceipt(scope, key, digest, response string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO request_receipts (scope,idempotency_key,request_digest,response_json) VALUES (?, ?, ?, ?)`, scope, key, digest, response)
	return err
}

func (tx *Tx) ReplaceReceiptResponse(scope, key, previous, response string) error {
	result, err := tx.conn.ExecContext(tx.ctx, `UPDATE request_receipts SET response_json=?
		WHERE scope=? AND idempotency_key=? AND response_json=?`, response, scope, key, previous)
	if err != nil {
		return err
	}
	changed, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if changed != 1 {
		return fmt.Errorf("receipt %s/%s no longer holds the expected response", scope, key)
	}
	return nil
}

func (tx *Tx) Item(id string) (storage.Item, error) {
	var result storage.Item
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT id, repository_id, request_json, created_at FROM work_items WHERE id=?", id).Scan(&result.ID, &result.RepositoryID, &result.Request, &result.CreatedAt)
	return result, err
}

func (tx *Tx) ItemIDRange(first, last string) ([]string, error) {
	rows, err := tx.conn.QueryContext(tx.ctx,
		"SELECT id FROM work_items WHERE id>=? AND id<=? ORDER BY id LIMIT 2", first, last)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		ids = append(ids, id)
	}
	return ids, rows.Err()
}

func (tx *Tx) InsertItem(item storage.Item) error {
	_, err := tx.conn.ExecContext(tx.ctx, "INSERT INTO work_items (id, repository_id, request_json, created_at) VALUES (?, ?, ?, ?)", item.ID, item.RepositoryID, item.Request, item.CreatedAt)
	return err
}

func (tx *Tx) CurrentExecution(id string) (storage.Execution, error) {
	row := tx.conn.QueryRowContext(tx.ctx, "SELECT "+tx.executionColumns()+` FROM executions AS current WHERE item_id=?
		AND NOT EXISTS (SELECT 1 FROM executions WHERE previous_id=current.id)`, id)
	return scanExecution(row)
}

func (tx *Tx) InsertExecution(id, itemID, state, details, now, repository string, priority int, readySince int64, previousID *string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO executions
		(id, item_id, previous_id, version, state_json, created_at, updated_at, queue_repository, queue_priority, ready_since)
		VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)`, id, itemID, previousID, state, now, now, repository, priority, readySince)
	if err != nil {
		return err
	}
	event := "intake"
	if previousID != nil {
		event = "rerun"
	}
	_, err = tx.conn.ExecContext(tx.ctx, `INSERT INTO transition_history (execution_id,version,attempt_id,event,details_json,state_json,created_at) VALUES (?, 1, NULL, ?, ?, ?, ?)`, id, event, details, state, now)
	return err
}

func (tx *Tx) Links(itemID string) ([]storage.Link, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, "SELECT upstream_id, milestone FROM work_dependencies WHERE item_id=? ORDER BY upstream_id", itemID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []storage.Link{}
	for rows.Next() {
		var link storage.Link
		if err := rows.Scan(&link.UpstreamID, &link.Milestone); err != nil {
			return nil, err
		}
		result = append(result, link)
	}
	return result, rows.Err()
}

func (tx *Tx) InsertLink(itemID string, link storage.Link) error {
	_, err := tx.conn.ExecContext(tx.ctx, "INSERT INTO work_dependencies (item_id, upstream_id, milestone) VALUES (?, ?, ?)", itemID, link.UpstreamID, link.Milestone)
	return err
}

func (tx *Tx) Cycle(upstream, itemID string) (bool, error) {
	var found int
	err := tx.conn.QueryRowContext(tx.ctx, `WITH RECURSIVE reachable(id) AS (
		VALUES `+tx.sql(`(?)`, `(?::bytea)`)+` UNION SELECT d.upstream_id FROM work_dependencies AS d JOIN reachable ON d.item_id=reachable.id
	) SELECT 1 FROM reachable WHERE id=? LIMIT 1`, upstream, itemID).Scan(&found)
	if err == storage.ErrNotFound {
		return false, nil
	}
	return err == nil, err
}

func (tx *Tx) LatestReply(executionID string) (*storage.Reply, error) {
	result := storage.Reply{AnsweredBy: "owner"}
	var details string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT version, created_at, details_json FROM transition_history
		WHERE execution_id=? AND event=`+tx.text("reply")+` ORDER BY version DESC LIMIT 1`, executionID).Scan(&result.Version, &result.CreatedAt, &details)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var decoded struct {
		Answer     string  `json:"answer"`
		AnsweredBy *string `json:"answered_by"`
	}
	if err := json.Unmarshal([]byte(details), &decoded); err != nil {
		return nil, err
	}
	result.Answer = decoded.Answer
	if decoded.AnsweredBy != nil {
		result.AnsweredBy = *decoded.AnsweredBy
	}
	return &result, nil
}

func (tx *Tx) Writer(tokenDigest string) (storage.Writer, error) {
	var writer storage.Writer
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT writer.id, writer.item_id, writer.execution_id
		FROM writers AS writer JOIN executions AS execution ON execution.id=writer.execution_id
		WHERE writer.token_digest=? AND writer.ended_at IS NULL
		AND execution.status NOT IN `+tx.terminalStatuses(), tokenDigest).Scan(&writer.ID, &writer.ItemID, &writer.ExecutionID)
	return writer, err
}
