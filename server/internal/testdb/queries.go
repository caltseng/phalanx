package testdb

import "github.com/caltseng/phalanx/server/internal/storage"

const QueryTime = "2026-12-02T00:00:00.000000+00:00"
const QueryState = `{"stage":"development","status":"queued","target":"checked_in","publication_mode":"ready","final_output":null}`
const QueryRequest = `{"goal":"ALPHA 🚀","target":"checked_in","target_branch":"main","output_type":"pull_request","label":"group","priority":0}`
const ClosedQueryState = `{"stage":"delivery","status":"completed","target":"checked_in","publication_mode":"ready","final_output":{"url":"https://github.com/example/repo/pull/2","revision":{"head":"head","base":"base"},"draft":false,"merge_commit":"merged"}}`

// SeedQueries writes one row through each typed storage operation so backend tests share a fixture.
func SeedQueries(tx storage.Tx) error {
	operations := []func() error{
		func() error { return tx.Register("repo", "https://github.com/example/repo", QueryTime) },
		func() error { return tx.InsertCaptain("captain", "native-session", "revision", "[]", QueryTime, nil) },
		func() error {
			return tx.InsertItem(storage.Item{ID: "item", RepositoryID: "repo", Request: QueryRequest, CreatedAt: QueryTime})
		},
		func() error {
			return tx.InsertItem(storage.Item{ID: "upstream", RepositoryID: "repo", Request: QueryRequest, CreatedAt: QueryTime})
		},
		func() error {
			return tx.InsertExecution("execution", "item", QueryState, "{}", QueryTime, "repo", 0, 0, nil)
		},
		func() error {
			return tx.InsertExecution("up-execution", "upstream", QueryState, "{}", QueryTime, "repo", 0, 0, nil)
		},
		func() error {
			return tx.InsertItem(storage.Item{ID: "closed-item", RepositoryID: "repo", Request: QueryRequest, CreatedAt: QueryTime})
		},
		func() error {
			return tx.InsertExecution("closed-execution", "closed-item", ClosedQueryState, "{}", QueryTime, "repo", 0, 0, nil)
		},
		func() error {
			return tx.InsertLink("item", storage.Link{UpstreamID: "upstream", Milestone: "checked_in"})
		},
		func() error { return tx.InsertAttempt("attempt", "execution", "development", QueryTime) },
		func() error {
			return tx.InsertWriter(storage.WriterRecord{ID: "writer", ExecutionID: "execution", ItemID: "item", CaptainID: "captain", Runtime: "test", Nonce: "nonce", TokenDigest: "token", CreatedAt: QueryTime, Building: true})
		},
		func() error { return tx.InsertDraft("execution", "draft", "report 🚀") },
		func() error { return tx.EnqueueFinalization("execution", 1) },
		func() error { return tx.SaveReceipt("scope", "key", "digest", "{ \"exact\" : 1e0 }") },
		func() error { return tx.InsertTitle("item", 1, ptr("TITLE 🚀"), QueryTime) },
		func() error { return tx.RecordArchive("session", "blocked", "reason", "owner", QueryTime) },
		func() error { return tx.SaveUsage("writer", 1, QueryTime, ptr(`{"state":"partial"}`), nil) },
		func() error { return tx.InsertScoutPass("pass", 1, QueryTime) },
		func() error { return tx.SetScoutCursor("repo", QueryTime, 1) },
		func() error {
			return tx.RecordScoutSource(storage.ScoutSource{RepositoryID: "repo", Number: 1, URL: "https://github.com/example/repo/issues/1", Fingerprint: "fingerprint", IssueState: "open", State: "needs_owner", Reason: "reason", ObservedBy: "captain", ObservedAt: QueryTime, ResumeTrigger: "wake"})
		},
		func() error {
			_, err := tx.RecordObservation("execution", "https://github.com/example/repo/pull/1", "head", "digest", 1, QueryTime, `{"pr":{"url":"https://github.com/example/repo/pull/1","number":9007199254740993,"state":"OPEN","draft":false,"merged":false,"head_sha":"head","additions":1,"deletions":0},"ci":"passing","duplicates":[]}`)
			return err
		},
		func() error { _, err := tx.RecordLocalChecks("execution", "head", 1, QueryTime, "[]"); return err },
		func() error {
			_, err := tx.RecordObservation("closed-execution", "https://github.com/example/repo/pull/2", "head", "digest", 1, QueryTime,
				`{"pr":{"url":"https://github.com/example/repo/pull/2","number":2,"state":"CLOSED","draft":false,"merged":true,"head_sha":"head","additions":1e0,"deletions":0},"checks":"satisfied","duplicate_count":0}`)
			return err
		},
		func() error {
			return tx.InsertCaptainAction("action", "execution", "captain", 1, "held", "reason", QueryTime)
		},
		func() error {
			return tx.UpdateDependencyWait("execution", ptr(`[{"upstream_id":"upstream","milestone":"checked_in","reason":"pending"}]`), 0)
		},
	}
	for _, operation := range operations {
		if err := operation(); err != nil {
			return err
		}
	}
	return nil
}

func ptr[T any](value T) *T { return &value }
