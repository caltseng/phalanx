package postgres

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func TestSharedQueriesPreserveStorageContract(t *testing.T) {
	type testStore interface {
		storage.Store
		Close() error
	}
	for _, backend := range []struct {
		name string
		open func(*testing.T) testStore
	}{
		{"sqlite", func(t *testing.T) testStore {
			path, _ := testdb.New(t)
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
		})
	}
}
