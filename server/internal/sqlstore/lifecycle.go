package sqlstore

import (
	"errors"
	"fmt"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func (tx *Tx) UpdateExecution(id string, version int64, state, now string, readySince, retryAt *int64, retryCount int64) error {
	result, err := tx.conn.ExecContext(tx.ctx, `UPDATE executions SET version=?, state_json=?, updated_at=?,
		ready_since=?, retry_at=?, retry_count=?, dependency_wait_json=NULL WHERE id=? AND version=?`,
		version+1, state, now, readySince, retryAt, retryCount, id, version)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count != 1 {
		return errors.New("Execution update lost its transaction-local version fence")
	}
	return nil
}

func (tx *Tx) RecordHistory(id string, version int64, attemptID *string, event, details, state, now string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO transition_history (execution_id,version,attempt_id,event,details_json,state_json,created_at) VALUES (?, ?, ?, ?, ?, ?, ?)`,
		id, version, attemptID, event, details, state, now)
	return err
}

// Audit events advance the version without moving a completed execution's close time.
func (tx *Tx) AppendAuditEvent(row storage.Execution, event, details, now string) error {
	result, err := tx.conn.ExecContext(tx.ctx, `UPDATE executions SET version=version+1,
		updated_at=CASE WHEN outcome IS NULL THEN ? ELSE updated_at END WHERE id=? AND version=?`,
		now, row.ID, row.Version)
	if err != nil {
		return err
	}
	if n, err := result.RowsAffected(); err != nil {
		return err
	} else if n != 1 {
		return errors.New("Audit event lost its execution version fence")
	}
	return tx.RecordHistory(row.ID, row.Version+1, nil, event, details, string(row.State), now)
}

func (tx *Tx) IndependentReviewRequired(executionID string) (bool, error) {
	var required bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM transition_history WHERE execution_id=?
		AND event IN (`+tx.text("independent_review_required")+`,`+tx.text("independent_review")+`))`, executionID).Scan(&required)
	return required, err
}

// MergeFlagReviewed reports whether someone already recorded the outcome of reviewing this merge flag.
func (tx *Tx) MergeFlagReviewed(executionID, kind string) (bool, error) {
	var reviewed bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM transition_history WHERE execution_id=?
		AND event=`+tx.text("merge_flag_reviewed")+` AND `+tx.json("details_json", "kind")+`=?)`, executionID, kind).Scan(&reviewed)
	return reviewed, err
}

func (tx *Tx) exactHeadReviews() string {
	return ` FROM transition_history WHERE execution_id=? AND event=` + tx.text("independent_review") +
		` AND ` + tx.json("details_json", "pr_url") + `=? AND ` + tx.json("details_json", "head") + `=?`
}

func (tx *Tx) IndependentReviewApproved(executionID, prURL, head string, before *string) (bool, error) {
	query := `SELECT ` + tx.json("details_json", "verdict") + tx.exactHeadReviews()
	params := []any{executionID, prURL, head}
	if before != nil {
		query += " AND created_at<?"
		params = append(params, *before)
	}
	var verdict string
	err := tx.conn.QueryRowContext(tx.ctx, query+" ORDER BY version DESC LIMIT 1", params...).Scan(&verdict)
	if err == storage.ErrNotFound {
		return false, nil
	}
	return verdict == "APPROVE", err
}

func (tx *Tx) IndependentReviewReceipt(executionID, prURL, head, reviewerType, reviewerID, source string) (*storage.ReviewReceipt, error) {
	query := `SELECT version,created_at,` + tx.json("details_json", "verdict") + `,` + tx.json("details_json", "scope") +
		tx.exactHeadReviews() + ` AND ` + tx.json("details_json", "reviewer_type") + `=? AND ` +
		tx.json("details_json", "reviewer_id") + `=? AND ` + tx.json("details_json", "source") + `=?`
	var result storage.ReviewReceipt
	err := tx.conn.QueryRowContext(tx.ctx, query, executionID, prURL, head, reviewerType, reviewerID, source).
		Scan(&result.Version, &result.RecordedAt, &result.Verdict, &result.Scope)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) LatestIndependentReview(executionID, prURL, head string) (*storage.ReviewVerdict, error) {
	query := `SELECT ` + tx.json("details_json", "verdict") + `,` + tx.json("details_json", "reviewer_type") +
		`,` + tx.json("details_json", "reviewer_id") + tx.exactHeadReviews() + ` ORDER BY version DESC LIMIT 1`
	var result storage.ReviewVerdict
	err := tx.conn.QueryRowContext(tx.ctx, query, executionID, prURL, head).
		Scan(&result.Verdict, &result.ReviewerType, &result.ReviewerID)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	return &result, err
}

func (tx *Tx) IndependentReviewChanged(executionID, prURL, head, start, end string, approved bool) (bool, error) {
	comparison := "="
	if approved {
		comparison = "<>"
	}
	query := `SELECT EXISTS (SELECT 1` + tx.exactHeadReviews() + ` AND created_at>=? AND created_at<? AND ` +
		tx.json("details_json", "verdict") + comparison + tx.text("APPROVE") + `)`
	var changed bool
	err := tx.conn.QueryRowContext(tx.ctx, query, executionID, prURL, head, start, end).Scan(&changed)
	return changed, err
}

func (tx *Tx) HistoryDetails(id string, version int64) (string, error) {
	var result string
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT details_json FROM transition_history WHERE execution_id=? AND version=?", id, version).Scan(&result)
	return result, err
}

func (tx *Tx) StopIntentDetails(id string) (string, error) {
	var result string
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT details_json FROM transition_history
		WHERE execution_id=? AND event<>`+tx.text("host_merge")+` ORDER BY version DESC LIMIT 1`, id).Scan(&result)
	return result, err
}

func (tx *Tx) HasOutstandingWork(executionID string) (bool, error) {
	var found bool
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT EXISTS (SELECT 1 FROM attempts WHERE execution_id=? AND ended_at IS NULL)
		OR EXISTS (SELECT 1 FROM writers WHERE execution_id=? AND ended_at IS NULL)`, executionID, executionID).Scan(&found)
	return found, err
}

func (tx *Tx) EndWriters(executionID, reason, now string) error {
	if _, err := tx.conn.ExecContext(tx.ctx, "UPDATE executions SET handoff_head=NULL WHERE id=?", executionID); err != nil {
		return err
	}
	_, err := tx.conn.ExecContext(tx.ctx, `UPDATE writers SET ended_at=?, end_reason=?, attempt_id=NULL,
		building=0, building_requested_at=NULL, capacity_revision=capacity_revision+1
		WHERE execution_id=? AND ended_at IS NULL`, now, reason, executionID)
	return err
}

func (tx *Tx) EnqueueFinalization(executionID string, version int64) error {
	_, err := tx.conn.ExecContext(tx.ctx,
		"INSERT INTO report_finalizations(execution_id, intent_version, due_at) VALUES (?, ?, 0)", executionID, version)
	if err == nil {
		storage.HintMaintenance(tx.ctx)
	}
	return err
}

func (tx *Tx) DueFinalization(executionID string, now int64) (storage.FinalizationJob, error) {
	var job storage.FinalizationJob
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT execution_id, intent_version, failures
		FROM report_finalizations WHERE execution_id=? AND due_at<=?`, executionID, now).
		Scan(&job.ExecutionID, &job.IntentVersion, &job.Failures)
	return job, err
}

func (tx *Tx) DueFinalizations(now int64, limit int) ([]string, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT execution_id FROM report_finalizations
		WHERE due_at<=? ORDER BY due_at, execution_id LIMIT ?`, now, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		result = append(result, id)
	}
	return result, rows.Err()
}

func (tx *Tx) NextMaintenanceDue() (*int64, error) {
	var due *int64
	err := tx.conn.QueryRowContext(tx.ctx, `SELECT CASE
		WHEN EXISTS (SELECT 1 FROM dependency_refresh_jobs)
		  OR EXISTS (SELECT 1 FROM dependency_audit WHERE id=1 AND cursor IS NOT NULL) THEN 0
		ELSE (SELECT min(due_at) FROM report_finalizations WHERE due_at IS NOT NULL)
		END`).Scan(&due)
	return due, err
}

func (tx *Tx) ExecutionItem(executionID string) (string, error) {
	var itemID string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT item_id FROM executions WHERE id=?", executionID).Scan(&itemID)
	return itemID, err
}

func (tx *Tx) RecordFinalizationFailure(executionID string, failures int64, due *int64) error {
	_, err := tx.conn.ExecContext(tx.ctx, "UPDATE report_finalizations SET failures=?, due_at=? WHERE execution_id=?",
		failures, due, executionID)
	if err == nil && due != nil {
		storage.HintMaintenance(tx.ctx)
	}
	return err
}

func (tx *Tx) RetryFinalization(executionID string) (bool, error) {
	result, err := tx.conn.ExecContext(tx.ctx,
		"UPDATE report_finalizations SET failures=0, due_at=0 WHERE execution_id=? AND due_at IS NULL", executionID)
	if err != nil {
		return false, err
	}
	count, err := result.RowsAffected()
	if err == nil && count != 0 {
		storage.HintMaintenance(tx.ctx)
	}
	return count != 0, err
}

func (tx *Tx) DeleteFinalization(executionID string) error {
	_, err := tx.conn.ExecContext(tx.ctx, "DELETE FROM report_finalizations WHERE execution_id=?", executionID)
	return err
}

func (tx *Tx) Report(executionID string) (string, error) {
	var markdown string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT markdown FROM reports WHERE execution_id=?", executionID).Scan(&markdown)
	return markdown, err
}

func (tx *Tx) ExecutionStatus(executionID string) (string, error) {
	var status *string
	err := tx.conn.QueryRowContext(tx.ctx, "SELECT status FROM executions WHERE id=?", executionID).Scan(&status)
	if status == nil {
		return "", err
	}
	return *status, err
}

func (tx *Tx) InsertReport(executionID, markdown string) error {
	_, err := tx.conn.ExecContext(tx.ctx, `INSERT INTO reports (execution_id,markdown) VALUES (?, ?)`, executionID, markdown)
	return err
}

func (tx *Tx) AttemptStageExists(executionID, stage string) (bool, error) {
	var found bool
	err := tx.conn.QueryRowContext(tx.ctx,
		"SELECT EXISTS (SELECT 1 FROM attempts WHERE execution_id=? AND stage=?)", executionID, stage).Scan(&found)
	return found, err
}

func (tx *Tx) AttemptCounts(executionID string) (string, error) {
	rows, err := tx.conn.QueryContext(tx.ctx, `SELECT stage, count(*) FROM attempts WHERE execution_id=?
		GROUP BY stage ORDER BY stage`, executionID)
	if err != nil {
		return "", err
	}
	defer rows.Close()
	var counts []string
	for rows.Next() {
		var stage string
		var count int64
		if err := rows.Scan(&stage, &count); err != nil {
			return "", err
		}
		counts = append(counts, fmt.Sprintf("%s (%d)", stage, count))
	}
	if err := rows.Err(); err != nil {
		return "", err
	}
	if len(counts) == 0 {
		return "No stages claimed", nil
	}
	return strings.Join(counts, ", "), nil
}

func (tx *Tx) FinalizationSavepoint(perform func() error) error {
	if _, err := tx.conn.ExecContext(tx.ctx, "SAVEPOINT finalize_report"); err != nil {
		return err
	}
	if err := perform(); err != nil {
		_, rollback := tx.conn.ExecContext(tx.ctx, "ROLLBACK TO finalize_report")
		_, release := tx.conn.ExecContext(tx.ctx, "RELEASE finalize_report")
		if rollback != nil || release != nil {
			return errors.Join(err, rollback, release)
		}
		return &storage.FinalizationFailure{Cause: err}
	}
	_, err := tx.conn.ExecContext(tx.ctx, "RELEASE finalize_report")
	return err
}
