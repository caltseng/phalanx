package postgres

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func TestSharedQueriesPreserveStorageContract(t *testing.T) {
	// stampFor gives each pause a distinct stamp so an upsert that rewrites paused_at is visible.
	stampFor := func(reason string) string {
		return testdb.QueryTime[:len(testdb.QueryTime)-6] + map[string]string{
			"first": "+00:00", "Quota 🚀": "+01:00", "Seats": "+02:00"}[reason]
	}
	type testStore interface {
		storage.Store
		Close() error
	}
	for _, backend := range []struct {
		name string
		open func(*testing.T) testStore
	}{
		{"sqlite", func(t *testing.T) testStore {
			path, db := testdb.New(t)
			if _, err := db.Exec("INSERT INTO dispatch_settings VALUES (1, 0, 10, 5)"); err != nil {
				t.Fatal(err)
			}
			store, err := sqlite.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			return store
		}},
		{"postgres", func(t *testing.T) testStore {
			db, dsn := fixture(t)
			initialize(t, db)
			store, err := Open(context.Background(), dsn, 2)
			if err != nil {
				t.Fatal(err)
			}
			return store
		}},
	} {
		t.Run(backend.name, func(t *testing.T) {
			store := backend.open(t)
			t.Cleanup(func() {
				if err := store.Close(); err != nil {
					t.Error(err)
				}
			})
			ctx := context.Background()
			if err := store.Write(ctx, seedQueries); err != nil {
				t.Fatal(err)
			}
			if err := store.Write(ctx, func(tx storage.Tx) error {
				for id, request := range map[string]string{
					"bare-7":    `{"goal":"See https://github.com/Example/Repo/issues/7"}`,
					"note-7":    `{"goal":"https://github.com/example/repo/issues/70 then https://github.com/example/repo/issues/7, done"}`,
					"source-7":  `{"goal":"ALPHA","source_issue":{"number":7,"repository":"example/repo"}}`,
					"link-70":   `{"context_links":["https://github.com/example/repo/issues/70"],"goal":"ALPHA"}`,
					"link-700":  `{"goal":"https://github.com/example/repo/issues/700"}`,
					"source-70": `{"goal":"ALPHA","source_issue":{"number":70,"repository":"example/repo"}}`,
					"other":     `{"goal":"https://github.com/example/repo-two/issues/7","source_issue":{"number":7,"repository":"example/repo-two"}}`,
				} {
					if err := tx.InsertItem(storage.Item{ID: id, RepositoryID: "repo", Request: request, CreatedAt: testdb.QueryTime}); err != nil {
						return err
					}
				}
				history, err := tx.HistoricalIssueItems("repo", "Example/Repo")
				if err != nil {
					return err
				}
				ids := map[string][]string{}
				for number, rows := range history {
					for _, row := range rows {
						ids[number] = append(ids[number], row.ID)
					}
				}
				if want := map[string][]string{"7": {"bare-7", "note-7", "source-7"}, "70": {"link-70", "note-7", "source-70"},
					"700": {"link-700"}}; !reflect.DeepEqual(ids, want) {
					t.Fatal("issue history read the wrong items", ids)
				}
				for number, id := range map[int64]string{7: "source-7", 8: "source-70", 9: "bare-7"} {
					if err := tx.RecordScoutSource(storage.ScoutSource{RepositoryID: "repo", Number: number,
						URL: "https://github.com/example/repo/issues/7", Fingerprint: "fingerprint", IssueState: "open", State: "imported",
						Reason: "reason", ItemID: &id, ObservedBy: "captain", ObservedAt: testdb.QueryTime, ResumeTrigger: "wake"}); err != nil {
						return err
					}
				}
				imports, err := tx.ScoutImports()
				if err != nil {
					return err
				}
				if len(imports) != 2 || imports[0].ItemID != "source-70" || imports[1].ItemID != "bare-7" {
					t.Fatal("import review listed the wrong links", imports)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			if err := store.Read(ctx, func(tx storage.Tx) error {
				if _, err := tx.Item("missing"); !errors.Is(err, storage.ErrNotFound) {
					t.Fatal("missing record not translated inside callback", err)
				}
				if reply, err := tx.LatestReply("execution"); err != nil || reply != nil {
					t.Fatal("optional lookup changed", reply, err)
				}
				if cycle, err := tx.Cycle("missing", "item"); err != nil || cycle {
					t.Fatal("empty recursive query changed", cycle, err)
				}
				row, err := tx.OperatorExecution("execution")
				if err != nil {
					return err
				}
				if row.Goal == nil || *row.Goal != "ALPHA 🚀" ||
					row.DisplayTitle == nil || *row.DisplayTitle != "TITLE 🚀" ||
					row.PRNumber == nil || string(*row.PRNumber) != "9007199254740993" {
					t.Fatal("operator projection lost unrestricted strings or integer precision", row)
				}
				closed, err := tx.OperatorExecution("closed-execution")
				if err != nil {
					return err
				}
				if closed.PRAdditions == nil || string(*closed.PRAdditions) != "1e+00" {
					t.Fatal("REAL PR metric was coerced to INTEGER", closed.PRAdditions)
				}
				timeline, err := tx.Timeline("execution")
				if err != nil {
					return err
				}
				if len(timeline) != 4 {
					t.Fatal("missing timeline sources", timeline)
				}
				for i, event := range timeline {
					if event.Event != []string{"intake", "github_observation", "local_checks", "captain_action"}[i] ||
						!json.Valid(event.Details) || !json.Valid(event.State) {
						t.Fatal("timeline evidence order or JSON changed", timeline)
					}
				}
				events, err := tx.OperatorEvents("execution", nil, 10)
				if err != nil {
					return err
				}
				if len(events) != 4 || events[1].Reason == nil ||
					*events[1].Reason != "Observed https://github.com/example/repo/pull/1 OPEN at head" {
					t.Fatal("operator timeline projection changed", events)
				}
				prerequisites, err := tx.OperatorPrerequisites("execution")
				if err != nil {
					return err
				}
				if len(prerequisites) != 1 || prerequisites[0].ItemID != "upstream" {
					t.Fatal("JSON dependency iterator changed", prerequisites)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			rollback := errors.New("leave the fixture unchanged")
			if err := store.Write(ctx, func(tx storage.Tx) error {
				waiting := `{"stage":"development","status":"waiting_for_input","target":"checked_in","publication_mode":"ready","final_output":null,"stopping":null,"pending_output":null,"wait":{"reason":"why","trigger":"Captain reply"}}`
				if err := tx.UpdateExecution("up-execution", 1, waiting, testdb.QueryTime, nil, nil, 0); err != nil {
					return err
				}
				counts, err := tx.OperatorOpenCounts()
				if err != nil {
					return err
				}
				stopping := strings.Replace(waiting, `"stopping":null`, `"stopping":"cancelled"`, 1)
				if err := tx.UpdateExecution("up-execution", 2, stopping, testdb.QueryTime, nil, nil, 0); err != nil {
					return err
				}
				stopped, err := tx.OperatorOpenCounts()
				if err != nil {
					return err
				}
				isStopping := func(count storage.OperatorOpenCount) bool { return count.Stopping }
				if slices.ContainsFunc(counts, isStopping) || !slices.ContainsFunc(stopped, isStopping) {
					t.Fatal("open counts lost which work is stopping", counts, stopped)
				}
				triggers := map[string]string{}
				for _, count := range counts {
					triggers[count.Status] = count.WaitTrigger
				}
				if trigger, found := triggers["queued"]; len(counts) != 2 || !found || trigger != "" || triggers["waiting_for_input"] != "Captain reply" {
					t.Fatal("open counts lost who answers a question", counts)
				}
				if overdue, err := tx.ActiveOverdue("2099-01-01T00:00:00.000000+00:00", ""); err != nil || len(overdue) != 1 || overdue[0].Held {
					t.Fatal("overdue projection changed", overdue, err)
				}
				if reviewed, err := tx.MergeFlagReviewed("execution", "merge_outside_check_in_target"); err != nil || reviewed {
					t.Fatal("unreviewed merge flag reads as reviewed", reviewed, err)
				}
				if holds, err := tx.ActiveCaptainHolds(); err != nil || len(holds) != 1 {
					t.Fatal("Captain holds changed", holds, err)
				}
				return rollback
			}); !errors.Is(err, rollback) {
				t.Fatal(err)
			}
			if err := store.Write(ctx, func(tx storage.Tx) error {
				pr := "https://github.com/example/repo/pull/1"
				stamp := "2026-12-02T00:00:01.000000+00:00"
				payload := func(head string) string { return `{"pr":{"head_sha":"` + head + `"}}` }
				for _, head := range []string{"tie-z", "tie-a"} {
					if _, err := tx.RecordObservation("execution", pr, head, head, 1, stamp, payload(head)); err != nil {
						return err
					}
				}
				if _, err := tx.RecordLocalChecks("execution", "tie-a", 1, stamp, `["tie-a only"]`); err != nil {
					return err
				}
				closedPR := "https://github.com/example/repo/pull/2"
				if _, err := tx.RecordObservation("closed-execution", closedPR, "head", "deploy", 1, testdb.QueryTime, `{"deployment":{}}`); err != nil {
					return err
				}
				if _, err := tx.RecordObservation("closed-execution", closedPR, "newer", "newer", 1, stamp, payload("newer")); err != nil {
					return err
				}
				latest, err := tx.LatestObservationTime("execution")
				if err != nil || latest == nil || *latest != stamp {
					t.Fatal("wrong freshness cutoff", latest, err)
				}
				missing, err := tx.LatestObservationTime("absent")
				if err != nil || missing != nil {
					t.Fatal("empty observations must have no cutoff", missing, err)
				}
				all, err := tx.ObservationProjections("")
				if err != nil {
					return err
				}
				for _, id := range []string{"execution", "closed-execution", "absent"} {
					scoped, err := tx.ObservationProjections(id)
					if err != nil {
						return err
					}
					expected := slices.DeleteFunc(slices.Clone(all), func(row storage.ObservationProjection) bool { return row.ExecutionID != id })
					if len(scoped) != len(expected) || len(scoped) > 0 && scoped[0].ObservationJSON != expected[0].ObservationJSON {
						t.Fatal("scoped projection changed eligibility or tie order", id, scoped, expected)
					}
					if id == "execution" && (len(scoped) != 1 || scoped[0].ObservationJSON != payload("tie-a") ||
						scoped[0].FailuresJSON == nil || *scoped[0].FailuresJSON != `["tie-a only"]`) {
						t.Fatal("scoped projection did not keep the selected head and its checks", scoped)
					}
					if id == "closed-execution" && (len(scoped) != 1 || scoped[0].LastObservedAt != testdb.QueryTime) {
						t.Fatal("newer non-deployment observation masked the terminal deployment", scoped)
					}
				}
				retryAt := "2026-12-02T00:00:02.000000+00:00"
				if _, err := tx.RecordObservation("execution", pr, "tie-z", "tie-z", 1, retryAt, payload("tie-z")); err != nil {
					return err
				}
				scoped, err := tx.ObservationProjections("execution")
				if err != nil {
					return err
				}
				if len(scoped) != 1 || scoped[0].ObservedAt != stamp || scoped[0].LastObservedAt != retryAt ||
					scoped[0].ObservationJSON != payload("tie-z") || scoped[0].CheckedAt != nil {
					t.Fatal("retry did not refresh only the selected observation", scoped)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			if err := store.Write(ctx, func(tx storage.Tx) error {
				row, err := tx.Execution("item", "execution")
				if err != nil {
					return err
				}
				pr := "https://github.com/example/repo/pull/1"
				verdict := `{"pr_url":"https://github.com/example/repo/pull/1","head":"reviewed-head","verdict":"APPROVE","reviewer_type":"agent","reviewer_id":"reviewer","source":"run 1","scope":"diff"}`
				if err := tx.AppendAuditEvent(row, "independent_review", verdict, testdb.QueryTime); err != nil {
					return err
				}
				if required, err := tx.IndependentReviewRequired(row.ID); err != nil || !required {
					t.Fatal("review requirement was not persisted", required, err)
				}
				if approved, err := tx.IndependentReviewApproved(row.ID, pr, "reviewed-head", nil); err != nil || !approved {
					t.Fatal("exact-head approval was not found", approved, err)
				}
				cutoff := testdb.QueryTime
				if approved, err := tx.IndependentReviewApproved(row.ID, pr, "reviewed-head", &cutoff); err != nil || approved {
					t.Fatal("approval did not strictly precede the merge", approved, err)
				}
				if receipt, err := tx.IndependentReviewReceipt(row.ID, pr, "reviewed-head", "agent", "reviewer", "run 1"); err != nil ||
					receipt == nil || receipt.Version != row.Version+1 || receipt.Verdict != "APPROVE" {
					t.Fatal("review source did not resolve to its original receipt", receipt, err)
				}
				if changed, err := tx.IndependentReviewChanged(row.ID, pr, "reviewed-head", cutoff, "2026-12-02T00:00:01.000000+00:00", false); err != nil || !changed {
					t.Fatal("approval change inside the merge time window was not found", changed, err)
				}
				if known, err := tx.WriterIdentityExists(row.ID, "writer"); err != nil || !known {
					t.Fatal("writer identity was not found", known, err)
				}
				request := `{"goal":"Close issue","source_issue":{"repository":"example/repo","number":42}}`
				if err := tx.InsertItem(storage.Item{ID: "issue-item", RepositoryID: "repo", Request: request, CreatedAt: testdb.QueryTime}); err != nil {
					return err
				}
				if err := tx.InsertExecution("issue-execution", "issue-item", testdb.ClosedQueryState, "{}", testdb.QueryTime, "repo", 0, 0, nil); err != nil {
					return err
				}
				candidates, err := tx.IssueClosureCandidates("repo", "", "", 2)
				if err != nil || len(candidates) != 1 || candidates[0].ExecutionID != "issue-execution" {
					t.Fatal("eligible source issue delivery not found", candidates, err)
				}
				row, err = tx.Execution("issue-item", "issue-execution")
				if err != nil {
					return err
				}
				claimTime := "2026-12-02T00:00:01.000000+00:00"
				if err := tx.AppendAuditEvent(row, "issue_closure_claimed", `{"claim_id":"writer"}`, claimTime); err != nil {
					return err
				}
				updated, err := tx.Execution("issue-item", row.ID)
				if err != nil || updated.Version != row.Version+1 || updated.UpdatedAt != row.UpdatedAt {
					t.Fatal("closure claim moved the execution's close time or did not advance its version", updated, err)
				}
				candidates, err = tx.IssueClosureCandidates("repo", "", "2026-12-01T23:59:59.000000+00:00", 2)
				if err != nil || len(candidates) != 0 {
					t.Fatal("active closure claim was offered again", candidates, err)
				}
				candidates, err = tx.IssueClosureCandidates("repo", "", claimTime, 2)
				if err != nil || len(candidates) != 1 {
					t.Fatal("expired closure claim was not offered again", candidates, err)
				}
				event, _, stamp, err := tx.LatestIssueClosure(row.ID)
				if err != nil || event != "issue_closure_claimed" || stamp != claimTime {
					t.Fatal("closure claim was not persisted", event, stamp, err)
				}
				for _, id := range []string{"small", "empty"} {
					if err := tx.Register(id, "https://github.com/example/"+id, testdb.QueryTime); err != nil {
						return err
					}
				}
				for n := 0; n < 53; n++ {
					repo := "repo"
					if n == 52 {
						repo = "small"
					}
					itemID, executionID := fmt.Sprintf("batch-item-%02d", n), fmt.Sprintf("batch-execution-%02d", n)
					if err := tx.InsertItem(storage.Item{ID: itemID, RepositoryID: repo, Request: request, CreatedAt: testdb.QueryTime}); err != nil {
						return err
					}
					if err := tx.InsertExecution(executionID, itemID, testdb.ClosedQueryState, "{}", testdb.QueryTime, repo, 0, 0, nil); err != nil {
						return err
					}
				}
				repos := []string{"small", "repo", "empty"}
				pages, err := tx.IssueClosureFirstPages(repos, claimTime, 51)
				if err != nil {
					return err
				}
				if len(pages["repo"]) != 51 || len(pages["small"]) != 1 || len(pages["empty"]) != 0 {
					t.Fatalf("batch did not retain separate page limits: %+v", pages)
				}
				for _, repo := range repos {
					single, err := tx.IssueClosureCandidates(repo, "", claimTime, 51)
					if err != nil || !reflect.DeepEqual(pages[repo], single) {
						t.Fatalf("%s: batch differs from single-repo page: %v", repo, err)
					}
				}
				remaining, err := tx.IssueClosureCandidates("repo", pages["repo"][49].ExecutionID, claimTime, 51)
				if err != nil || len(remaining) != 3 || remaining[2].ExecutionID != "issue-execution" {
					t.Fatalf("continuation lost remaining or expired work: %v, %v", remaining, err)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			var callbackFailure *storage.Failure
			err := store.Write(ctx, func(tx storage.Tx) error {
				err := tx.SaveReceipt("scope", "key", "digest", "{}")
				if !errors.As(err, &callbackFailure) {
					t.Fatal("constraint error not translated inside callback", err)
				}
				return err
			})
			if !storage.IsFailure(err) || callbackFailure == nil {
				t.Fatal("constraint failure lost at transaction boundary", err)
			}
			replaced := `{"finalized":"<exact>"}`
			if err := store.Write(ctx, func(tx storage.Tx) error {
				if err := tx.ReplaceReceiptResponse("scope", "key", "{}", replaced); err == nil {
					t.Fatal("stale receipt response was replaced")
				}
				return tx.ReplaceReceiptResponse("scope", "key", "{ \"exact\" : 1e0 }", replaced)
			}); err != nil {
				t.Fatal(err)
			}
			if err := store.Read(ctx, func(tx storage.Tx) error {
				receipt, err := tx.Receipt("scope", "key")
				if err != nil || receipt.Response != replaced || receipt.Digest != "digest" {
					t.Fatal("receipt response was not replaced exactly", receipt, err)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
			if err := store.Write(ctx, func(tx storage.Tx) error {
				for _, pause := range [][3]string{{"codex", "", "first"}, {"codex", "", "Quota 🚀"}, {"copilot-app", "team", "Seats"}} {
					if err := tx.PauseDispatchScope(pause[0], pause[1], pause[2], stampFor(pause[2]), nil); err != nil {
						return err
					}
				}
				if err := tx.ResumeDispatchScope("copilot-app", "other"); err != nil {
					return err
				}
				// A timed pause applies strictly before its resume time and lapses from then on.
				resumeAt := "2026-12-07T10:00:00.000000+00:00"
				if err := tx.PauseDispatchScope("copilot-cli", "", "Rate limited", stampFor("first"), &resumeAt); err != nil {
					return err
				}
				timed, err := tx.DispatchSettings("2026-12-07T09:59:59.999999+00:00")
				if err != nil || len(timed.PausedScopes) != 3 || timed.PausedScopes[2].ResumeAt == nil ||
					*timed.PausedScopes[2].ResumeAt != resumeAt {
					t.Fatal("timed pause missing before its resume time", timed.PausedScopes, err)
				}
				settings, err := tx.DispatchSettings(resumeAt)
				if err != nil {
					return err
				}
				want := []storage.DispatchPause{{Runtime: "codex", Reason: "Quota 🚀", PausedAt: stampFor("first")},
					{Runtime: "copilot-app", Account: "team", Reason: "Seats", PausedAt: stampFor("Seats")}}
				if len(settings.PausedScopes) != 2 || settings.PausedScopes[0] != want[0] || settings.PausedScopes[1] != want[1] {
					t.Fatal("scoped dispatch pauses changed", settings.PausedScopes)
				}
				if err := tx.ResumeDispatchScope("codex", ""); err != nil {
					return err
				}
				settings, err = tx.DispatchSettings(resumeAt)
				if err == nil && (len(settings.PausedScopes) != 1 || settings.PausedScopes[0].Runtime != "copilot-app") {
					t.Fatal("scoped resume removed the wrong pause", settings.PausedScopes)
				}
				return err
			}); err != nil {
				t.Fatal(err)
			}
			if err := store.Write(ctx, func(tx storage.Tx) error {
				if settings, err := tx.DispatchSettings(testdb.QueryTime); err != nil || settings.QuotaPausePercent != nil || len(settings.Quotas) != 0 {
					t.Fatal("quota monitoring not off by default", settings.QuotaPausePercent, settings.Quotas, err)
				}
				for _, percent := range []int64{25, 10} {
					if err := tx.SetQuotaPausePercent(&percent); err != nil {
						return err
					}
				}
				applied := "Quota 🚀 low"
				for _, row := range []storage.ProviderQuota{
					{Runtime: "codex", Account: "funded", CaptainID: "captain", ObservedAt: stampFor("first"),
						ReportedAt: stampFor("first"), Snapshot: []byte(`{"status":"unavailable"}`)},
					{Runtime: "codex", Account: "funded", CaptainID: "captain", ObservedAt: stampFor("Seats"),
						ReportedAt: stampFor("Seats"), Snapshot: []byte(`{"status":"observed","buckets":[]}`), AppliedPause: &applied},
				} {
					if err := tx.SaveProviderQuota(row); err != nil {
						return err
					}
				}
				missing, err := tx.ProviderQuota("codex", "")
				if err != nil || missing != nil {
					t.Fatal("unreported quota scope found", missing, err)
				}
				saved, err := tx.ProviderQuota("codex", "funded")
				if err != nil || saved == nil || saved.ObservedAt != stampFor("Seats") || saved.AppliedPause == nil ||
					*saved.AppliedPause != applied || string(saved.Snapshot) != `{"status":"observed","buckets":[]}` {
					t.Fatal("provider quota upsert changed", saved, err)
				}
				settings, err := tx.DispatchSettings(testdb.QueryTime)
				if err != nil || settings.QuotaPausePercent == nil || *settings.QuotaPausePercent != 10 || len(settings.Quotas) != 1 {
					t.Fatal("quota settings not projected", settings.QuotaPausePercent, settings.Quotas, err)
				}
				if err := tx.SetQuotaPausePercent(nil); err != nil {
					return err
				}
				settings, err = tx.DispatchSettings(testdb.QueryTime)
				if err == nil && settings.QuotaPausePercent != nil {
					t.Fatal("quota threshold not disabled", *settings.QuotaPausePercent)
				}
				return err
			}); err != nil {
				t.Fatal(err)
			}
		})
	}
}
