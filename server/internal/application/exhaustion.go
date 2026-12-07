package application

import (
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

// exhaustWriter ends a stopped writer whose provider reported quota or rate-limit
// exhaustion. Its open attempt returns to the queue at the same stage without
// counting a failure, keeping the stage's evidence; the writer's runtime and
// Captain account are paused until the reported reset time; and the ended
// binding lets a Captain in an unpaused scope register the next writer.
func (a *App) exhaustWriter(tx storage.Tx, writer storage.WriterRecord, report contract.Exhaustion, reporter, reason string) error {
	runtime, account, err := exhaustedScope(tx, writer)
	if err != nil {
		return err
	}
	now := a.Clock()
	var resumeAt *string
	if report.ResumeAt != nil {
		text := timestamp(report.ResumeAt.Time)
		resumeAt = &text
	}
	pause := "Provider exhaustion (" + report.Signal + ") reported by " + reporter + " for writer " + writer.ID + ": " + report.Evidence
	// A reset time already past proves the window reopened; no pause is needed.
	if report.ResumeAt == nil || report.ResumeAt.After(now) {
		if err := a.pauseExhaustedScope(tx, runtime, account, pause, resumeAt); err != nil {
			return err
		}
	}
	row, err := tx.Execution(writer.ItemID, writer.ExecutionID)
	if err != nil {
		return err
	}
	state, err := readState(row.State)
	if err != nil {
		return err
	}
	checkpoint := map[string]any{"stage": state.Stage, "candidate": state.Candidate, "primary_pr": state.PrimaryPR,
		"progress_note": writer.ProgressNote, "last_progress_at": writer.LastProgressAt}
	details := map[string]any{"exhaustion": map[string]any{"signal": report.Signal, "evidence": report.Evidence,
		"resume_at": resumeAt, "reported_by": reporter, "runtime": runtime, "account": account}, "checkpoint": checkpoint}
	return a.releaseWriter(tx, writer, reason, details)
}

// exhaustedScope is the writer's runtime and, when its Captain runs that same
// runtime, the Captain's declared account; otherwise every account of the runtime.
func exhaustedScope(tx storage.Tx, writer storage.WriterRecord) (string, string, error) {
	captain, err := tx.Captain(writer.CaptainID)
	if err != nil {
		return "", "", err
	}
	runtime, account, err := captainDispatchScope(captain)
	if err != nil {
		return "", "", err
	}
	if runtime != writer.Runtime {
		account = ""
	}
	return writer.Runtime, account, nil
}

// pauseExhaustedScope pauses one scope until resumeAt, never shortening an
// active pause of that exact scope; a nil resumeAt lasts until the owner resumes.
func (a *App) pauseExhaustedScope(tx storage.Tx, runtime, account, reason string, resumeAt *string) error {
	now := timestamp(a.Clock())
	current, err := tx.DispatchSettings(now)
	if err != nil {
		return err
	}
	for _, pause := range current.PausedScopes {
		if pause.Runtime == runtime && pause.Account == account &&
			(pause.ResumeAt == nil || (resumeAt != nil && *pause.ResumeAt >= *resumeAt)) {
			return nil
		}
	}
	return tx.PauseDispatchScope(runtime, account, reason, now, resumeAt)
}

// writerExhausted records a writer's own exhausted result for its open attempt.
// The writer must stop its session after the response; its binding has ended.
func (a *App) writerExhausted(tx storage.Tx, itemID, executionID, writerID string, request contract.WriterResult) (any, error) {
	_, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
	if err != nil {
		return nil, err
	}
	writer, err := boundWriter(tx, itemID, executionID, writerID)
	if err != nil {
		return nil, err
	}
	if writer.EndedAt != nil {
		return nil, &Conflict{"The writer has ended"}
	}
	if err := checkAttempt(tx, writerID, executionID, state, *request.AttemptID, request.Stage); err != nil {
		return nil, err
	}
	if !sameText(writer.AttemptID, request.AttemptID) {
		return nil, &Conflict{"Writer, attempt, or stage is no longer current"}
	}
	if err := a.exhaustWriter(tx, writer, *request.Exhaustion, "writer "+writer.ID, "provider exhausted"); err != nil {
		return nil, err
	}
	writer, err = writerRecord(tx, writer.ID)
	if err != nil {
		return nil, err
	}
	return a.bindingWithContext(tx, writer, nil)
}
