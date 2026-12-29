package application

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const externalPR = "https://github.com/example/fixture/pull/7"

func externalRequest(base string) contract.ExternalDelivery {
	merged := contract.Timestamp{Time: time.Date(2026, 12, 29, 2, 28, 8, 0, time.UTC)}
	method := "squash_or_rebase"
	return contract.ExternalDelivery{ExpectedVersion: "1", Reason: "Delivered by a direct session", CaptainID: pointer("captain"),
		TargetBase: "main", PR: &contract.ObservedPull{Number: "7", State: "closed", Merged: true, HeadRef: "direct/fix",
			HeadSHA: strings.Repeat("a", 40), BaseRef: base, BaseSHA: strings.Repeat("b", 40),
			MergeCommit: pointer(strings.Repeat("c", 40)), MergeMethod: &method, MergedAt: &merged}}
}

func externalStore(t *testing.T) (*App, *sql.DB) {
	t.Helper()
	app, db := writerStore(t, 2, 1)
	if _, err := db.Exec("UPDATE work_dependencies SET milestone='checked_in'"); err != nil {
		t.Fatal(err)
	}
	return app, db
}

func externalState(t *testing.T, db *sql.DB) (State, int64) {
	t.Helper()
	var text string
	var version int64
	if err := db.QueryRow("SELECT state_json,version FROM executions WHERE id='execution'").Scan(&text, &version); err != nil {
		t.Fatal(err)
	}
	state, err := readState([]byte(text))
	if err != nil {
		t.Fatal(err)
	}
	return state, version
}

func requireReleased(t *testing.T, app *App, merge string) {
	t.Helper()
	var pins []resolved
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		var err error
		pins, _, err = resolveDependencies(tx, "down")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if len(pins) != 1 || pins[0].Revision != merge || pins[0].Reference != externalPR {
		t.Fatal("external delivery did not release the checked_in dependent at its merge commit", pins)
	}
}

func TestExternalDeliveryCompletesCheckedInWorkAndReleasesDependents(t *testing.T) {
	app, db := externalStore(t)
	request := externalRequest("main")
	if _, err := app.RecordExternalDelivery(context.Background(), "up", "execution", request, "runner", pointer("key")); err != nil {
		t.Fatal(err)
	}
	state, version := externalState(t, db)
	if state.Status != Completed || state.Stage != Delivery || !sameText(state.PrimaryPR, pointer(externalPR)) ||
		state.FinalOutput == nil || state.FinalOutput.PR == nil || !sameText(state.FinalOutput.PR.MergeCommit, request.PR.MergeCommit) ||
		!sameText(state.FinalOutput.PR.MergedAt, pointer("2026-12-29T02:28:08+00:00")) || version != 2 {
		t.Fatal("external delivery did not complete the execution with the merged PR", state, version)
	}
	var details string
	if err := db.QueryRow("SELECT details_json FROM transition_history WHERE event='external_delivery'").Scan(&details); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"captain_id":"captain"`, `"actor":"runner"`, `"reason":"Delivered by a direct session"`,
		`"previous_status":"queued"`, `"repair":false`, `"merge_commit":"` + *request.PR.MergeCommit} {
		if !strings.Contains(details, want) {
			t.Fatal("history omits", want, details)
		}
	}
	requireReleased(t, app, *request.PR.MergeCommit)
	if _, err := app.RecordExternalDelivery(context.Background(), "up", "execution", request, "runner", pointer("key")); err != nil {
		t.Fatal("idempotent replay failed", err)
	}
	request.Reason = "different"
	if _, err := app.RecordExternalDelivery(context.Background(), "up", "execution", request, "runner", nil); err == nil {
		t.Fatal("a completed execution accepted a second external delivery")
	}
}

func TestExternalDeliveryRepairsVerifiedCancellation(t *testing.T) {
	app, db := externalStore(t)
	cancelled := Start(MergedTarget, ReadyMode)
	cancelled.Status = Cancelled
	cancelled.FinalOutput = &FinalOutput{Report: &StoredReport{Reference: "/report"}}
	text, err := contract.Canonical(cancelled)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec("UPDATE executions SET state_json=?, ready_since=NULL", text); err != nil {
		t.Fatal(err)
	}
	request := externalRequest("main")
	_, err = app.RecordExternalDelivery(context.Background(), "up", "execution", request, "owner", nil)
	if err == nil || !strings.Contains(err.Error(), "explicit repair") {
		t.Fatal("a cancelled execution was completed without an explicit repair", err)
	}
	request.Repair = true
	if _, err := app.RecordExternalDelivery(context.Background(), "up", "execution", request, "owner", nil); err != nil {
		t.Fatal(err)
	}
	state, _ := externalState(t, db)
	if state.Status != Completed || state.FinalOutput.PR == nil {
		t.Fatal("repair did not record checked_in", state)
	}
	requireReleased(t, app, *request.PR.MergeCommit)
}

func TestExternalDeliveryRefusesUnverifiableOrUnsafeEvidence(t *testing.T) {
	for _, test := range []struct {
		name, want string
		prepare    func(*testing.T, *App, *sql.DB, *contract.ExternalDelivery)
	}{
		{"other_base", "merged into release, not the item's target branch main", func(t *testing.T, _ *App, _ *sql.DB, r *contract.ExternalDelivery) {
			r.PR.BaseRef = "release"
		}},
		{"item_target_overrides_base", "merged into main, not the item's target branch release", func(t *testing.T, _ *App, db *sql.DB, _ *contract.ExternalDelivery) {
			if _, err := db.Exec(`UPDATE work_items SET request_json='{"target_branch":"release"}' WHERE id='up'`); err != nil {
				t.Fatal(err)
			}
		}},
		{"repair_open_execution", "only to a cancelled execution", func(t *testing.T, _ *App, _ *sql.DB, r *contract.ExternalDelivery) {
			r.Repair = true
		}},
		{"active_writer", "active writer or open attempt", func(t *testing.T, app *App, _ *sql.DB, r *contract.ExternalDelivery) {
			if _, err := app.RegisterWriter(context.Background(), "up", "execution", contract.WriterRegistration{
				ExpectedVersion: "1", CaptainID: "captain", Runtime: "synthetic-runtime",
				Nonce: "synthetic-external-01", TokenDigest: contract.Digest("external-token")}); err != nil {
				t.Fatal(err)
			}
			r.ExpectedVersion = "2"
		}},
		{"ended_captain", "ended Captain", func(t *testing.T, _ *App, db *sql.DB, _ *contract.ExternalDelivery) {
			if _, err := db.Exec("UPDATE captains SET state='ended'"); err != nil {
				t.Fatal(err)
			}
		}},
		{"report_target", "only records a checked_in target", func(t *testing.T, _ *App, db *sql.DB, _ *contract.ExternalDelivery) {
			text, err := contract.Canonical(Start(ReadyTarget, ReadyMode))
			if err != nil {
				t.Fatal(err)
			}
			if _, err := db.Exec("UPDATE executions SET state_json=?", text); err != nil {
				t.Fatal(err)
			}
		}},
		{"stale_version", "version has changed", func(t *testing.T, _ *App, _ *sql.DB, r *contract.ExternalDelivery) {
			r.ExpectedVersion = "9"
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			app, db := externalStore(t)
			request := externalRequest("main")
			test.prepare(t, app, db, &request)
			_, before := externalState(t, db)
			_, err := app.RecordExternalDelivery(context.Background(), "up", "execution", request, "runner", nil)
			var conflict *Conflict
			if !errors.As(err, &conflict) || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("want conflict %q, got %v", test.want, err)
			}
			state, after := externalState(t, db)
			if after != before || state.Status == Completed {
				t.Fatal("refused external delivery changed the execution", state, after)
			}
		})
	}
}

func TestExternalDeliveryContractRequiresVerifiedMerge(t *testing.T) {
	body := map[string]any{"expected_version": json.Number("1"), "reason": "direct", "target_base": "main",
		"pr": map[string]any{"number": json.Number("7"), "state": "open", "merged": false, "draft": false, "head_ref": "fix",
			"head_sha": strings.Repeat("a", 40), "base_ref": "main", "base_sha": strings.Repeat("b", 40)}}
	_, issues := contract.ValidateExternalDelivery(body, contract.ObjectKeys(body))
	if len(issues) != 1 || !strings.Contains(issues[0].Msg, "merged, closed, non-draft PR") {
		t.Fatal("an unmerged PR passed external delivery validation", issues)
	}
}
