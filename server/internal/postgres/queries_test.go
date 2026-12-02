package postgres

import (
	"context"
	"encoding/json"
	"errors"
	"go/ast"
	"go/parser"
	"go/token"
	"reflect"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

const queryTime = "2026-12-02T00:00:00.000000+00:00"
const queryState = `{"stage":"development","status":"queued","target":"checked_in","publication_mode":"ready","final_output":null}`
const queryRequest = `{"goal":"ALPHA\u0000🚀","target":"checked_in","target_branch":"main","output_type":"pull_request","label":"group","priority":0}`
const closedQueryState = `{"stage":"delivery","status":"completed","target":"checked_in","publication_mode":"ready","final_output":{"url":"https://github.com/example/repo/pull/2","revision":{"head":"head","base":"base"},"draft":false,"merge_commit":"merged"}}`

func seedQueries(tx storage.Tx) error {
	operations := []func() error{
		func() error { return tx.Register("repo", "https://github.com/example/repo", queryTime) },
		func() error { return tx.InsertCaptain("captain", "native-session", "revision", "[]", queryTime, nil) },
		func() error {
			return tx.InsertItem(storage.Item{ID: "item", RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime})
		},
		func() error {
			return tx.InsertItem(storage.Item{ID: "upstream", RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime})
		},
		func() error { return tx.InsertExecution("execution", "item", queryState, queryTime, "repo", 0, 0, nil) },
		func() error {
			return tx.InsertExecution("up-execution", "upstream", queryState, queryTime, "repo", 0, 0, nil)
		},
		func() error {
			return tx.InsertItem(storage.Item{ID: "closed-item", RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime})
		},
		func() error {
			return tx.InsertExecution("closed-execution", "closed-item", closedQueryState, queryTime, "repo", 0, 0, nil)
		},
		func() error {
			return tx.InsertLink("item", storage.Link{UpstreamID: "upstream", Milestone: "checked_in"})
		},
		func() error { return tx.InsertAttempt("attempt", "execution", "development", queryTime) },
		func() error {
			return tx.InsertWriter(storage.WriterRecord{ID: "writer", ExecutionID: "execution", ItemID: "item", CaptainID: "captain", Runtime: "test", Nonce: "nonce", TokenDigest: "token", CreatedAt: queryTime, Building: true})
		},
		func() error { return tx.InsertDraft("execution", "draft", "report\u0000🚀") },
		func() error { return tx.EnqueueFinalization("execution", 1) },
		func() error { return tx.SaveReceipt("scope", "key", "digest", "{ \"exact\" : 1e0 }") },
		func() error { return tx.InsertTitle("item", 1, ptr("TITLE\u0000🚀"), queryTime) },
		func() error { return tx.RecordArchive("session", "blocked", "reason", "owner", queryTime) },
		func() error { return tx.SaveUsage("writer", 1, queryTime, ptr(`{"state":"partial"}`), nil) },
		func() error { return tx.InsertScoutPass("pass", 1, queryTime) },
		func() error {
			return tx.RecordScoutSource(storage.ScoutSource{RepositoryID: "repo", Number: 1, URL: "https://github.com/example/repo/issues/1", Fingerprint: "fingerprint", IssueState: "open", State: "needs_owner", Reason: "reason", ObservedBy: "captain", ObservedAt: queryTime, ResumeTrigger: "wake"})
		},
		func() error {
			_, err := tx.RecordObservation("execution", "https://github.com/example/repo/pull/1", "head", "digest", 1, queryTime, `{"pr":{"url":"https://github.com/example/repo/pull/1","number":9007199254740993,"state":"OPEN","draft":false,"merged":false,"head_sha":"head","additions":1,"deletions":0},"ci":"passing","duplicates":[]}`)
			return err
		},
		func() error { _, err := tx.RecordLocalChecks("execution", "head", 1, queryTime, "[]"); return err },
		func() error {
			_, err := tx.RecordObservation("closed-execution", "https://github.com/example/repo/pull/2", "head", "digest", 1, queryTime,
				`{"pr":{"url":"https://github.com/example/repo/pull/2","number":2,"state":"CLOSED","draft":false,"merged":true,"head_sha":"head","additions":1e0,"deletions":0},"checks":"satisfied","duplicate_count":0}`)
			return err
		},
		func() error {
			return tx.InsertCaptainAction("action", "execution", "captain", 1, "held", "reason", queryTime)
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

// Enumerate the authoritative interface, so a newly added typed operation
// cannot quietly escape the dialect audit. Each operation runs on identical
// populated snapshots and rolls back; semantic edge cases have focused tests.
func TestTypedQueryParity(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	pg, err := Open(context.Background(), dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pg.Close() })
	path, localDB := testdb.New(t)
	for _, statement := range []string{
		"INSERT INTO dispatch_settings VALUES(1,0,10,5)",
		"INSERT INTO dependency_audit VALUES(1,NULL)",
		"INSERT INTO issue_scout_settings(id) VALUES(1)",
		"INSERT INTO operator_change VALUES('opaque')",
	} {
		if _, err := localDB.Exec(statement); err != nil {
			t.Fatal(err)
		}
	}
	local, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { local.Close() })
	for _, backend := range []storage.Store{local, pg} {
		if err := backend.Write(context.Background(), seedQueries); err != nil {
			t.Fatal(err)
		}
	}
	file, err := parser.ParseFile(token.NewFileSet(), "../storage/store.go", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var contract *ast.InterfaceType
	ast.Inspect(file, func(node ast.Node) bool {
		if spec, ok := node.(*ast.TypeSpec); ok && spec.Name.Name == "Tx" {
			contract = spec.Type.(*ast.InterfaceType)
		}
		return true
	})
	for _, field := range contract.Methods.List {
		name := field.Names[0].Name
		t.Run(name, func(t *testing.T) {
			signature := field.Type.(*ast.FuncType)
			var expected []byte
			var expectedErr error
			for index, backend := range []storage.Store{local, pg} {
				err := backend.Write(context.Background(), func(tx storage.Tx) error {
					method := reflect.ValueOf(tx).MethodByName(name)
					var args []reflect.Value
					argIndex := 0
					for _, parameter := range signature.Params.List {
						for _, parameterName := range parameter.Names {
							args = append(args, queryArgument(name, parameterName.Name, method.Type().In(argIndex)))
							argIndex++
						}
					}
					results := method.Call(args)
					var operationErr error
					if last := results[len(results)-1]; !last.IsNil() {
						operationErr = last.Interface().(error)
					}
					var values []any
					for _, result := range results[:len(results)-1] {
						values = append(values, result.Interface())
					}
					encoded, err := json.Marshal(values)
					if err != nil {
						t.Fatal(err)
					}
					if index == 0 {
						expected, expectedErr = encoded, operationErr
					} else if (expectedErr == nil) != (operationErr == nil) {
						t.Errorf("SQLite error=%v; PostgreSQL error=%v", expectedErr, operationErr)
					} else if operationErr == nil && name != "OperatorChangeToken" && !sameJSON(expected, encoded) {
						t.Errorf("SQLite %s\nPostgreSQL %s", expected, encoded)
					} else if operationErr != nil && !errors.Is(operationErr, storage.ErrNotFound) {
						var failure *storage.Failure
						if errors.As(operationErr, &failure) && !strings.HasPrefix(failure.Name, "POSTGRES_23") {
							t.Errorf("PostgreSQL dialect failure: %v (SQLite %v)", operationErr, expectedErr)
						}
					}
					return errQueryRollback
				})
				if !errors.Is(err, errQueryRollback) {
					t.Fatal(err)
				}
			}
		})
	}
}

var errQueryRollback = errors.New("rollback query fixture operation")

func sameJSON(left, right []byte) bool {
	decode := func(data []byte) any {
		decoder := json.NewDecoder(strings.NewReader(string(data)))
		decoder.UseNumber()
		var result any
		if err := decoder.Decode(&result); err != nil {
			panic(err)
		}
		return result
	}
	return reflect.DeepEqual(decode(left), decode(right))
}

func queryArgument(method, name string, typ reflect.Type) reflect.Value {
	var value any
	switch typ {
	case reflect.TypeFor[storage.Item]():
		value = storage.Item{ID: "new-item", RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime}
	case reflect.TypeFor[storage.Link]():
		value = storage.Link{UpstreamID: "upstream", Milestone: "checked_in"}
	case reflect.TypeFor[storage.FlagRecord]():
		value = storage.FlagRecord{Kind: "test", ItemID: "item", ExecutionID: "execution", CaptainID: "captain", Reason: "reason", Recovery: "retry", FirstSeen: queryTime, UpdatedAt: queryTime}
	case reflect.TypeFor[storage.WriterRecord]():
		value = storage.WriterRecord{ID: "new-writer", ItemID: "upstream", ExecutionID: "up-execution", CaptainID: "captain", Runtime: "test", Nonce: "new-nonce", TokenDigest: "new-token", CreatedAt: queryTime}
	case reflect.TypeFor[storage.ScoutSource]():
		value = storage.ScoutSource{RepositoryID: "repo", Number: 2, URL: "url", Fingerprint: "fingerprint", IssueState: "open", State: "needs_owner", Reason: "reason", ObservedBy: "captain", ObservedAt: queryTime, ResumeTrigger: "wake"}
	case reflect.TypeFor[storage.OperatorFilter]():
		value = storage.OperatorFilter{Query: ptr("alpha\u0000🚀")}
	case reflect.TypeFor[func() error]():
		value = func() error { return nil }
	default:
		if typ.Kind() == reflect.Slice && typ.Elem().Kind() == reflect.String {
			value = []string{"captain"}
		} else if typ.Kind() == reflect.Slice && typ.Elem() == reflect.TypeFor[storage.Link]() {
			value = []storage.Link{{UpstreamID: "upstream", Milestone: "checked_in"}}
		} else if typ.Kind() == reflect.String || typ == reflect.TypeFor[*string]() {
			text := map[string]string{
				"itemID": "item", "executionID": "execution", "captainID": "captain", "writerID": "writer",
				"repositoryID": "repo", "upstreamID": "upstream", "upstream": "upstream", "sessionID": "session",
				"attemptID": "attempt", "scope": "scope", "key": "key", "digest": "digest", "response": "{\"exact\":1}",
				"tokenDigest": "token", "nonce": "nonce", "revision": "draft", "markdown": "report",
				"now": queryTime, "stamp": queryTime, "observedAt": queryTime, "startedAt": queryTime,
				"cutoff": "2030-01-01", "launchCutoff": "2030-01-01", "closedCutoff": "2030-01-01",
				"wait":  "[]",
				"label": "group", "repositories": `["repo"]`, "pickup": "[]", "focus": "[]", "sessions": "[]",
				"request": queryRequest, "state": queryState, "event": "result", "details": "{}", "counts": "{}",
				"payload": `{"pr":null}`, "failures": "[]", "url": "https://github.com/example/repo/pull/1",
				"head": "head", "fingerprint": "fingerprint", "decision": "approved", "outcome": "archived",
				"status": "completed", "action": "held", "reportedBy": "owner", "owner": "captain",
			}[name]
			if name == "id" {
				text = "new"
				switch method {
				case "Captain", "CaptainPickup", "CaptainHeartbeat", "CaptainReinforcement", "CaptainHasOpenWriters":
					text = "captain"
				case "Repository":
					text = "repo"
				case "Item", "CurrentExecution":
					text = "item"
				case "UpdateExecution", "HistoryDetails":
					text = "execution"
				case "EndAttempt", "AttemptActive", "AttemptStage":
					text = "attempt"
				case "ScoutPass", "ExpiredScoutPage", "ClaimScoutPage", "CompleteScoutPage", "ScoutFailure":
					text = "pass"
				}
			}
			if name == "state" {
				switch method {
				case "CaptainHeartbeat":
					text = "active"
				case "ConfirmWriter":
					text = "busy"
				case "CompleteScoutPage":
					text = "running"
				}
			}
			if typ == reflect.TypeFor[*string]() {
				value = ptr(text)
			} else {
				value = text
			}
		} else if typ.Kind() == reflect.Int || typ.Kind() == reflect.Int64 || typ.Kind() == reflect.Pointer && typ.Elem().Kind() == reflect.Int64 {
			n := int64(1)
			if name == "limit" || name == "size" {
				n = 32
			}
			if name == "nowMS" || name == "now" || name == "cutoffMS" {
				n = 1000
			}
			if name == "version" && method == "RecordHistory" {
				n = 2
			}
			if name == "revision" && method == "InsertTitle" {
				n = 2
			}
			if typ.Kind() == reflect.Int {
				value = int(n)
			} else if typ.Kind() == reflect.Pointer {
				value = ptr(n)
			} else {
				value = n
			}
		} else if typ.Kind() == reflect.Bool {
			value = true
		} else {
			return reflect.Zero(typ)
		}
	}
	return reflect.ValueOf(value)
}
