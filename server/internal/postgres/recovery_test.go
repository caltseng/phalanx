package postgres

import (
	"context"
	"encoding/json"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestDependencyHalfBatchRecoveryAndPeerSafeStartup(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	ctx := context.Background()
	store, err := Open(ctx, dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	closed := application.Start(application.MergedTarget, application.ReadyMode)
	closed.Stage, closed.Status = application.Delivery, application.Completed
	closed.FinalOutput = &application.FinalOutput{PR: &application.PullRequest{
		URL: "https://github.com/e/r/pull/1", Revision: application.Revision{Head: "head", Base: "base"},
		MergeCommit: ptr("merged"),
	}}
	state, err := json.Marshal(closed)
	if err != nil {
		t.Fatal(err)
	}
	err = store.Write(ctx, func(tx storage.Tx) error {
		if err := tx.Register("repo", "https://github.com/e/r", queryTime); err != nil {
			return err
		}
		if err := tx.InsertItem(storage.Item{ID: "upstream", RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime}); err != nil {
			return err
		}
		if err := tx.InsertExecution("up", "upstream", string(state), "{}", queryTime, "repo", 0, 0, nil); err != nil {
			return err
		}
		for i := 0; i < 67; i++ {
			item := fmt.Sprintf("item-%03d", i)
			if err := tx.InsertItem(storage.Item{ID: item, RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime}); err != nil {
				return err
			}
			if err := tx.InsertExecution(item, item, queryState, "{}", queryTime, "repo", 0, 0, nil); err != nil {
				return err
			}
			if err := tx.InsertLink(item, storage.Link{UpstreamID: "upstream", Milestone: "checked_in"}); err != nil {
				return err
			}
			if err := tx.UpdateDependencyWait(item, ptr(`[{"upstream_id":"upstream"}]`), 0); err != nil {
				return err
			}
		}
		return tx.ScheduleDependencyRefresh("upstream", ptr(""), 1)
	})
	if err != nil {
		t.Fatal(err)
	}
	first := application.New(store)
	if worked, err := first.ProcessRefresh(ctx); err != nil || !worked {
		t.Fatal(worked, err)
	}
	// Simulate a fresh process after exactly one durable batch. Its startup
	// audit must not reset an already active peer cursor.
	peer, err := Open(ctx, dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { peer.Close() })
	var cursor string
	if err := peer.Read(ctx, func(tx storage.Tx) error {
		_, value, err := tx.FirstDependencyJob()
		cursor = value
		return err
	}); err != nil || cursor != "item-031" {
		t.Fatal("half-batch cursor", cursor, err)
	}
	err = peer.Write(ctx, func(tx storage.Tx) error { return tx.SetDependencyAuditCursor(ptr("item-031")) })
	if err != nil {
		t.Fatal(err)
	}
	restarted := application.New(peer)
	if err := restarted.StartReconciliation(ctx); err != nil {
		t.Fatal(err)
	}
	if err := peer.Read(ctx, func(tx storage.Tx) error {
		value, err := tx.DependencyAuditCursor()
		if value == nil || *value != "item-063" {
			t.Error("startup reset peer audit instead of advancing", value)
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var workers sync.WaitGroup
	failures := make(chan error, 2)
	for _, app := range []*application.App{first, restarted} {
		workers.Add(1)
		go func() {
			defer workers.Done()
			pass, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			for i := 0; i < 5; i++ {
				next, err := app.RunMaintenancePass(pass, time.Second, time.Second)
				if err != nil {
					failures <- err
					return
				}
				if next == nil {
					return
				}
			}
		}()
	}
	workers.Wait()
	close(failures)
	for err := range failures {
		t.Error(err)
	}
	if err := peer.Read(ctx, func(tx storage.Tx) error {
		jobs, audit, err := tx.HasDependencyJobs()
		if jobs || audit {
			t.Error("durable jobs not drained")
		}
		for i := 0; i < 67; i++ {
			id := fmt.Sprintf("item-%03d", i)
			blocked, err := tx.DependencyWaitPresent(id)
			if err != nil {
				return err
			}
			if blocked {
				t.Error("missing dependency effect", id)
			}
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
}
