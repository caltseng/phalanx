package application

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestProviderExhaustionPausesOnlyItsScopeAndRequeuesOnce(t *testing.T) {
	for _, provider := range []struct{ runtime, funded, signal string }{
		{"codex", "copilot-app", "codex_error_info:usageLimitExceeded"},
		{"copilot-app", "codex", "session_error_type:quota"},
		{"copilot-cli", "codex", "session_error_type:rate_limit"},
		{"claude-code", "codex", "claude_code_error:rate_limit"},
	} {
		for _, next := range []string{"funded", "resumed"} {
			t.Run(provider.runtime+"/"+next, func(t *testing.T) {
				exhaustAndRequeue(t, provider.runtime, provider.funded, provider.signal, next)
			})
		}
	}
}

func exhaustAndRequeue(t *testing.T, runtime, funded, signal, next string) {
	ctx := context.Background()
	app, db := writerStore(t, 3, 2)
	now := time.Now().UTC().Truncate(time.Microsecond)
	app.Clock = func() time.Time { return now }
	stamp := timestamp(now)
	if _, err := db.Exec(`UPDATE captains SET pickup_json=json_object('repositories',json_object(),'runtime',?,'account','team')`,
		runtime); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO captains(id,session_ref,charter_revision,pickup_json,state,created_at,heartbeat_at)
		VALUES ('funded','funded-session','synthetic-charter',json_object('repositories',json_object(),'runtime',?),'active',?,?)`,
		funded, stamp, stamp); err != nil {
		t.Fatal(err)
	}
	register := func(captain, provider, nonce, version string) (any, error) {
		return app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{ExpectedVersion: json.Number(version),
			CaptainID: captain, Runtime: provider, Nonce: nonce, TokenDigest: contract.Digest(nonce)})
	}
	first, err := register("captain", runtime, "exhausted-writer-0001", "1")
	if err != nil {
		t.Fatal(err)
	}
	_, writerID, _ := decodeBinding(t, first)
	note := "committed parser; tests next"
	if _, err := app.WriterProgress(ctx, writerID, contract.WriterProgress{Note: &note}); err != nil {
		t.Fatal(err)
	}
	resume := now.Add(time.Hour)
	body := map[string]any{
		"captain_id": "captain", "writer_id": writerID, "reason": "native session failed", "stopped": true,
		"exhaustion": map[string]any{"signal": signal, "evidence": "provider refused the turn", "resume_at": timestamp(resume)},
	}
	withdrawal, issues := contract.ValidateWriterWithdrawal(body, contract.ObjectKeys(body))
	if len(issues) != 0 {
		t.Fatalf("provider exhaustion rejected: %+v", issues)
	}
	if _, err := app.WithdrawWriter(ctx, "up", "execution", withdrawal); err != nil {
		t.Fatal(err)
	}
	var status, stage, event, details string
	var retries, openWriters, openAttempts int
	if err := db.QueryRow(`SELECT e.status,e.stage,e.retry_count,
		(SELECT count(*) FROM writers WHERE ended_at IS NULL),(SELECT count(*) FROM attempts WHERE ended_at IS NULL),
		h.event,h.details_json FROM executions e JOIN transition_history h ON h.execution_id=e.id AND h.version=e.version`).
		Scan(&status, &stage, &retries, &openWriters, &openAttempts, &event, &details); err != nil {
		t.Fatal(err)
	}
	if status != "queued" || stage != "development" || retries != 0 || openWriters != 0 || openAttempts != 0 || event != "exhausted" {
		t.Fatal("exhaustion did not cleanly requeue the attempt", status, stage, retries, openWriters, openAttempts, event)
	}
	var recorded struct {
		Exhaustion struct{ Signal, Runtime, Account string } `json:"exhaustion"`
		Checkpoint struct {
			Stage        string `json:"stage"`
			ProgressNote string `json:"progress_note"`
		} `json:"checkpoint"`
	}
	if err := json.Unmarshal([]byte(details), &recorded); err != nil || recorded.Exhaustion.Signal != signal ||
		recorded.Exhaustion.Runtime != runtime || recorded.Exhaustion.Account != "team" ||
		recorded.Checkpoint.Stage != "development" || recorded.Checkpoint.ProgressNote != note {
		t.Fatal("exhaustion evidence or checkpoint missing", details, err)
	}
	var pausedRuntime, account, resumeAt string
	if err := db.QueryRow("SELECT runtime,account,resume_at FROM dispatch_pauses").Scan(&pausedRuntime, &account, &resumeAt); err != nil ||
		pausedRuntime != runtime || account != "team" || resumeAt != timestamp(resume) {
		t.Fatal("exhaustion did not pause exactly its scope until the reset", pausedRuntime, account, resumeAt, err)
	}
	if _, err := register("captain", runtime, "exhausted-writer-0002", "3"); err == nil ||
		!strings.Contains(err.Error(), "Dispatch is paused for runtime "+runtime+" account team until") {
		t.Fatal("exhausted scope registered a new writer before its reset", err)
	}
	captain, provider := "funded", funded
	if next == "resumed" {
		now = resume
		captain, provider = "captain", runtime
	}
	taken, err := register(captain, provider, "next-writer-0001", "3")
	if err != nil {
		t.Fatal("eligible scope could not take the requeued work", err)
	}
	if _, _, claimed := decodeBinding(t, taken); claimed == nil {
		t.Fatal("next writer did not claim the requeued stage", string(responseJSON(t, taken)))
	}
	if _, err := register("funded", funded, "duplicate-writer-0001", "4"); err == nil {
		t.Fatal("a second writer was registered for the requeued execution")
	}
	if err := db.QueryRow(`SELECT (SELECT count(*) FROM writers WHERE ended_at IS NULL),
		(SELECT count(*) FROM attempts WHERE ended_at IS NULL)`).Scan(&openWriters, &openAttempts); err != nil ||
		openWriters != 1 || openAttempts != 1 {
		t.Fatal("requeued work ran more than once", openWriters, openAttempts, err)
	}
	if _, err := app.WriterNext(ctx, writerID); err == nil {
		t.Fatal("the exhausted writer kept acting after its binding ended")
	}
}

func TestProviderExhaustionNeverShortensAnIndefinitePause(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC().Truncate(time.Microsecond)
	app.Clock = func() time.Time { return now }
	if _, err := db.Exec("INSERT INTO dispatch_pauses(runtime,account,reason,paused_at) VALUES('codex','','Owner pause',?)",
		timestamp(now)); err != nil {
		t.Fatal(err)
	}
	later := timestamp(now.Add(time.Hour))
	if err := app.Store.Write(context.Background(), func(tx storage.Tx) error {
		return app.pauseExhaustedScope(tx, "codex", "", "Provider exhaustion", &later)
	}); err != nil {
		t.Fatal(err)
	}
	var reason string
	var resumeAt *string
	if err := db.QueryRow("SELECT reason,resume_at FROM dispatch_pauses").Scan(&reason, &resumeAt); err != nil ||
		reason != "Owner pause" || resumeAt != nil {
		t.Fatal("exhaustion shortened an indefinite pause", reason, resumeAt, err)
	}
}

func TestGenericFailuresAreNotClassifiedAsExhaustion(t *testing.T) {
	for name, exhaustion := range map[string]string{
		"unknown signal":   `{"signal":"http_status:503","evidence":"Service Unavailable"}`,
		"missing evidence": `{"signal":"session_error_type:quota"}`,
		"blank evidence":   `{"signal":"session_error_type:quota","evidence":" "}`,
		"not stopped":      `{"signal":"session_error_type:quota","evidence":"quota"}`,
	} {
		stopped := "true"
		if name == "not stopped" {
			stopped = "false"
		}
		value, _, err := contract.Decode([]byte(`{"captain_id":"c","writer_id":"w","reason":"quota","stopped":` + stopped +
			`,"exhaustion":` + exhaustion + `}`))
		if err != nil {
			t.Fatal(err)
		}
		if _, issues := contract.ValidateWriterWithdrawal(value, contract.ObjectKeys(value)); len(issues) == 0 {
			t.Fatal(name, "accepted as exhaustion")
		}
	}
	// Writers cannot self-report exhaustion: their session is still running.
	value, _, err := contract.Decode([]byte(`{"expected_version":2,"attempt_id":"a","stage":"development","outcome":"exhausted"}`))
	if err != nil {
		t.Fatal(err)
	}
	if _, issues := contract.ValidateWriterResult(value, contract.ObjectKeys(value)); len(issues) == 0 {
		t.Fatal("a writer result reported exhaustion")
	}

	ctx := context.Background()
	app, db := writerStore(t, 2, 1)
	first, err := app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{ExpectedVersion: "1",
		CaptainID: "captain", Runtime: "codex", Nonce: "generic-failure-0001", TokenDigest: contract.Digest("generic")})
	if err != nil {
		t.Fatal(err)
	}
	_, writerID, attempt := decodeBinding(t, first)
	reason := "upstream returned HTTP 429 Too Many Requests"
	if _, err := app.WriterResult(ctx, "up", "execution", writerID, contract.WriterResult{ExpectedVersion: "2",
		AttemptID: attempt, Stage: "development", Outcome: "failed", FailureReason: &reason}, nil); err != nil {
		t.Fatal(err)
	}
	var pauses, retries int
	if err := db.QueryRow("SELECT (SELECT count(*) FROM dispatch_pauses),(SELECT retry_count FROM executions)").
		Scan(&pauses, &retries); err != nil || pauses != 0 || retries != 1 {
		t.Fatal("a generic failure paused a provider or skipped its retry count", pauses, retries, err)
	}
}

func TestExhaustedRetriesWaitOnACaptainNotTheOwner(t *testing.T) {
	ctx := context.Background()
	app, db := writerStore(t, 2, 1)
	first, err := app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{ExpectedVersion: "1",
		CaptainID: "captain", Runtime: "codex", Nonce: "fifth-failure-0001", TokenDigest: contract.Digest("fifth")})
	if err != nil {
		t.Fatal(err)
	}
	_, writerID, attempt := decodeBinding(t, first)
	if _, err := db.Exec("UPDATE executions SET retry_count=4 WHERE id='execution'"); err != nil {
		t.Fatal(err)
	}
	reason := "package registry timed out"
	if _, err := app.WriterResult(ctx, "up", "execution", writerID, contract.WriterResult{ExpectedVersion: "2",
		AttemptID: attempt, Stage: "development", Outcome: "failed", FailureReason: &reason}, nil); err != nil {
		t.Fatal(err)
	}
	var status, trigger string
	if err := db.QueryRow("SELECT status,json_extract(state_json,'$.wait.trigger') FROM executions WHERE id='execution'").
		Scan(&status, &trigger); err != nil || status != "waiting_for_input" || trigger != captainReply {
		t.Fatal("a fifth technical failure asks the owner instead of a Captain", status, trigger, err)
	}
}
