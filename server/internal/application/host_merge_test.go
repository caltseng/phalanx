package application

import (
	"context"
	"database/sql"
	"encoding/json"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

var (
	mergeHead  = strings.Repeat("a", 40)
	mergedAs   = strings.Repeat("c", 40)
	laterHead  = strings.Repeat("b", 40)
	mergeScope = contract.MergeAuthorization{ItemID: pointer("up")}
)

// mergeStore holds a confirmed writer delivering a ready PR whose exact head has an independent approval.
func mergeStore(t *testing.T) (*App, *sql.DB, string) {
	t.Helper()
	app, db := externalStore(t)
	ctx := context.Background()
	bound, err := app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{ExpectedVersion: "1",
		CaptainID: "captain", Runtime: "codex", Nonce: "host-merge-nonce-01", TokenDigest: contract.Digest("token")})
	if err != nil {
		t.Fatal(err)
	}
	_, writer, _ := decodeBinding(t, bound)
	state := Start(MergedTarget, ReadyMode)
	state.Stage, state.Status = Delivery, WaitingForExternal
	state.PrimaryPR, state.Candidate = pointer(externalPR), &mergeHead
	state.Wait = &Wait{"Waiting for GitHub", "Merge"}
	encoded, err := contract.Canonical(state)
	if err != nil {
		t.Fatal(err)
	}
	for _, statement := range []string{"UPDATE attempts SET ended_at=started_at",
		"UPDATE writers SET building=0,attempt_id=NULL,confirmed_at=created_at"} {
		if _, err := db.Exec(statement); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := db.Exec("UPDATE executions SET state_json=? WHERE id='execution'", encoded); err != nil {
		t.Fatal(err)
	}
	review(t, app, db, writer, mergeHead, "APPROVE")
	return app, db, writer
}

func reviewHead(t *testing.T, db *sql.DB, head string) contract.ReviewHead {
	t.Helper()
	var version string
	if err := db.QueryRow("SELECT CAST(version AS TEXT) FROM executions WHERE id='execution'").Scan(&version); err != nil {
		t.Fatal(err)
	}
	return contract.ReviewHead{ExpectedVersion: json.Number(version), PRURL: externalPR, Head: head}
}

func review(t *testing.T, app *App, db *sql.DB, writer, head, verdict string) {
	t.Helper()
	if _, err := app.WriterReview(context.Background(), writer, contract.WriterReview{ReviewHead: reviewHead(t, db, head),
		ReviewerType: "agent", ReviewerID: "reviewer", Independent: true, Verdict: verdict, Scope: "All", Source: verdict + head}); err != nil {
		t.Fatal(err)
	}
}

func requestMerge(t *testing.T, app *App, db *sql.DB, writer, head string) openMergeRequest {
	t.Helper()
	result, err := app.WriterMergeRequest(context.Background(), writer, reviewHead(t, db, head))
	if err != nil {
		t.Fatal(err)
	}
	return result.(openMergeRequest)
}

func hostMerge(app *App, request, outcome string) (any, error) {
	body := contract.HostMerge{CaptainID: "captain", RequestID: request, Outcome: outcome}
	switch outcome {
	case mergeMerged:
		body.MergeCommit = &mergedAs
	case mergeRefused:
		body.Reason = pointer("A check failed")
	}
	return app.HostMerge(context.Background(), "up", "execution", body)
}

func requireConflict(t *testing.T, err error, want string) {
	t.Helper()
	if _, ok := err.(*Conflict); !ok || !strings.Contains(err.Error(), want) {
		t.Fatalf("got %v, want a conflict containing %q", err, want)
	}
}

func mergeFlags(t *testing.T, app *App) []FlagView {
	t.Helper()
	var flags []FlagView
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		_, live, err := liveSnapshot(tx, app.Clock())
		if err != nil {
			return err
		}
		flags, err = hostMergeFlags(tx, "", live, app.Clock())
		return err
	}); err != nil {
		t.Fatal(err)
	}
	return flags
}

func TestHostMergeNeedsAnOwnerGrantAndRecordsWhoAuthorizedTheExactHead(t *testing.T) {
	app, db, writer := mergeStore(t)
	ctx := context.Background()
	request := requestMerge(t, app, db, writer, mergeHead)
	if again := requestMerge(t, app, db, writer, mergeHead); again.ID != request.ID {
		t.Fatal("a repeated request asked again", request.ID, again.ID)
	}
	if flags := mergeFlags(t, app); len(flags) != 1 || !flags[0].NotifyOwner || flags[0].ExecutionID != "execution" {
		t.Fatal("want one owner action", flags)
	}
	_, err := hostMerge(app, request.ID, mergeStarted)
	requireConflict(t, err, "owner has not authorized")
	_, err = hostMerge(app, request.ID, mergeMerged)
	requireConflict(t, err, "never started")

	granted, err := app.AuthorizeMerge(ctx, mergeScope, "google:owner@example.com")
	if err != nil {
		t.Fatal(err)
	}
	grant := granted.(storage.MergeAuthorization)
	if grant.Subject != externalPR || !sameText(grant.Head, &mergeHead) {
		t.Fatal("grant", grant)
	}
	if flags := mergeFlags(t, app); len(flags) != 0 {
		t.Fatal("the owner action outlived the grant", flags)
	}
	if _, err := hostMerge(app, request.ID, mergeStarted); err != nil {
		t.Fatal(err)
	}
	for range 2 { // The second call replays a lost reply.
		if _, err := hostMerge(app, request.ID, mergeMerged); err != nil {
			t.Fatal(err)
		}
	}
	_, err = hostMerge(app, request.ID, mergeStarted)
	requireConflict(t, err, "already merged")
	var count int
	var details string
	if err := db.QueryRow("SELECT count(*),max(details_json) FROM transition_history WHERE event='host_merge'").Scan(&count, &details); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{grant.ID, "google:owner@example.com", mergeHead, mergedAs, `"authorization_scope":"pull_request"`} {
		if count != 1 || !strings.Contains(details, want) {
			t.Fatal("merge record lacks", want, count, details)
		}
	}
}

func TestStandingGrantsCoverOnlyTheirRepositoryOrRuntimeAndCanBeWithdrawn(t *testing.T) {
	app, db, writer := mergeStore(t)
	ctx := context.Background()
	request := requestMerge(t, app, db, writer, mergeHead)
	var repository string
	if err := db.QueryRow("SELECT repository_id FROM work_items WHERE id='up'").Scan(&repository); err != nil {
		t.Fatal(err)
	}
	if _, err := app.AuthorizeMerge(ctx, contract.MergeAuthorization{RepositoryID: pointer("absent")}, "owner"); err == nil {
		t.Fatal("granted an unregistered repository")
	}
	if _, err := app.AuthorizeMerge(ctx, contract.MergeAuthorization{Runtime: pointer("other")}, "owner"); err != nil {
		t.Fatal(err)
	}
	_, err := hostMerge(app, request.ID, mergeStarted)
	requireConflict(t, err, "owner has not authorized")
	for _, scope := range []contract.MergeAuthorization{{RepositoryID: &repository}, {Runtime: pointer("codex")}} {
		granted, err := app.AuthorizeMerge(ctx, scope, "owner")
		if err != nil {
			t.Fatal(err)
		}
		grant := granted.(storage.MergeAuthorization)
		if _, err := hostMerge(app, request.ID, mergeStarted); err != nil {
			t.Fatal(grant.Scope, err)
		}
		withdrawn, err := app.WithdrawMergeAuthorization(ctx, contract.MergeWithdrawal{ID: grant.ID}, "google:second")
		if err != nil || !sameText(withdrawn.(*storage.MergeAuthorization).WithdrawnBy, pointer("google:second")) {
			t.Fatal("withdrawal", withdrawn, err)
		}
		// Withdrawing between the claim and a retry wins.
		_, err = hostMerge(app, request.ID, mergeStarted)
		requireConflict(t, err, "owner has not authorized")
	}
}

func TestHostMergeRereadsEveryPhalanxGate(t *testing.T) {
	for _, test := range []struct{ name, change, want string }{
		{"review", "", "No recorded independent APPROVE"},
		{"head", "INSERT INTO publication_handoffs", "does not match the recorded candidate"},
		{"hold", `UPDATE executions SET state_json=json_set(state_json,'$.external_hold',json('{"reason":"Held","trigger":"Later"}'))`, "without a hold"},
		{"stop", `UPDATE executions SET state_json=json_set(state_json,'$.stopping','cancelled')`, "stopping"},
		{"rework", "UPDATE writers SET building=1", "outstanding rework"},
		{"writer", "UPDATE writers SET ended_at=created_at", "has ended"},
		{"dependency", "INSERT INTO work_dependencies (item_id,upstream_id,milestone) VALUES ('up','down','checked_in')", "prerequisite"},
	} {
		t.Run(test.name, func(t *testing.T) {
			app, db, writer := mergeStore(t)
			request := requestMerge(t, app, db, writer, mergeHead)
			if _, err := app.AuthorizeMerge(context.Background(), mergeScope, "owner"); err != nil {
				t.Fatal(err)
			}
			switch test.name {
			case "review":
				review(t, app, db, writer, mergeHead, "CHANGES_REQUIRED")
			case "head":
				if err := app.Store.Write(context.Background(), func(tx storage.Tx) error {
					return tx.SetHandoff("execution", &laterHead)
				}); err != nil {
					t.Fatal(err)
				}
			default:
				if _, err := db.Exec(test.change); err != nil {
					t.Fatal(err)
				}
			}
			_, err := hostMerge(app, request.ID, mergeStarted)
			requireConflict(t, err, test.want)
			if flags := mergeFlags(t, app); len(flags) != 0 {
				t.Fatal("asked the owner about a merge that cannot happen", flags)
			}
		})
	}
}

func TestHostMergeRequiresAReviewTheWriterNeverDeclared(t *testing.T) {
	app, db, writer := mergeStore(t)
	request := requestMerge(t, app, db, writer, mergeHead)
	if _, err := app.AuthorizeMerge(context.Background(), contract.MergeAuthorization{Runtime: pointer("codex")}, "owner"); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`DELETE FROM transition_history WHERE event='independent_review'`); err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		required, err := tx.IndependentReviewRequired("execution")
		if required {
			t.Fatal("the fixture still declares a review requirement")
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
	_, err := hostMerge(app, request.ID, mergeStarted)
	requireConflict(t, err, "No recorded independent APPROVE")
	_, err = app.WriterMergeRequest(context.Background(), writer, reviewHead(t, db, mergeHead))
	requireConflict(t, err, "No recorded independent APPROVE")
}

func TestARequestForAnotherPullRequestReplacesTheOpenOne(t *testing.T) {
	app, db, writer := mergeStore(t)
	first := requestMerge(t, app, db, writer, mergeHead)
	if _, err := db.Exec("UPDATE merge_requests SET pr_url='https://github.com/example/fixture/pull/6'"); err != nil {
		t.Fatal(err)
	}
	if second := requestMerge(t, app, db, writer, mergeHead); second.ID == first.ID || second.Status != mergeRequested {
		t.Fatal("replacement request", second)
	}
}

func TestANewHeadNeedsItsOwnReviewAndRequestUnderTheSamePullRequestGrant(t *testing.T) {
	app, db, writer := mergeStore(t)
	ctx := context.Background()
	first := requestMerge(t, app, db, writer, mergeHead)
	if _, err := app.AuthorizeMerge(ctx, mergeScope, "owner"); err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Write(ctx, func(tx storage.Tx) error { return tx.SetHandoff("execution", &laterHead) }); err != nil {
		t.Fatal(err)
	}
	_, err := app.WriterMergeRequest(ctx, writer, reviewHead(t, db, laterHead))
	requireConflict(t, err, "No recorded independent APPROVE")
	review(t, app, db, writer, laterHead, "APPROVE")
	second := requestMerge(t, app, db, writer, laterHead)
	_, err = hostMerge(app, first.ID, mergeStarted)
	requireConflict(t, err, "already refused")
	if _, err := hostMerge(app, second.ID, mergeStarted); err != nil {
		t.Fatal(err)
	}
	// A refused attempt is answered; asking again makes a new request, still without an owner question.
	if _, err := hostMerge(app, second.ID, mergeRefused); err != nil {
		t.Fatal(err)
	}
	if third := requestMerge(t, app, db, writer, laterHead); third.ID == second.ID || third.Authorization == nil {
		t.Fatal("retry after a refusal", third)
	}
	if flags := mergeFlags(t, app); len(flags) != 0 {
		t.Fatal("asked the owner again", flags)
	}
}
