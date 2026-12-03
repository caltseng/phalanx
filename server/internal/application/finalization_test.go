package application

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestUnavailableFinalizerReturnsCommittedPendingIntent(t *testing.T) {
	store, db := dependencyStore(t)
	putDependencyState(t, db, "stop", nil, Start(MergedTarget, ReadyMode))
	app := New(store)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	holder, err := db.Conn(ctx)
	if err != nil {
		t.Fatal(err)
	}

	defer holder.Close()
	app.afterIntent = func() {
		if _, err := holder.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
			t.Fatal(err)
		}
	}
	result, err := app.RequestStop(ctx, "up", "stop",
		contract.Cancellation{ExpectedVersion: "1", Reason: "Durable stop"}, Cancel, nil)
	if _, release := holder.ExecContext(context.Background(), "ROLLBACK"); release != nil {
		t.Fatal(release)
	}
	if err != nil {
		t.Fatal("committed intent was lost when phase-two store access failed", err)
	}
	var row storage.Execution
	if err := json.Unmarshal(responseJSON(t, result), &row); err != nil {
		t.Fatal(err)
	}
	state, err := readState(row.State)
	if err != nil || row.Version != 2 || state.PendingOutput == nil || *state.PendingOutput != Cancelled ||
		state.Status != WaitingForExternal || state.FinalOutput != nil {
		t.Fatal("store failure was normalized into a false closed success", string(responseJSON(t, result)), err)
	}
	var intents, reports int
	if err := db.QueryRow("SELECT count(*) FROM report_finalizations WHERE execution_id='stop'").Scan(&intents); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT count(*) FROM reports WHERE execution_id='stop'").Scan(&reports); err != nil {
		t.Fatal(err)
	}
	if intents != 1 || reports != 0 {
		t.Fatal("phase-two failure lost intent or invented stored Markdown", intents, reports)
	}
	app.afterIntent = nil
	finished, err := app.FinalizeAttempt(context.Background(), "stop")
	if err != nil || finished == nil {
		t.Fatal(err)
	}
	state, err = readState(finished.State)
	if err != nil || state.Status != Cancelled || state.PendingOutput != nil || state.FinalOutput == nil ||
		state.FinalOutput.Report == nil || finished.Version != 3 {
		t.Fatal("pending finalization did not resume exactly once", finished, err)
	}
}

func TestKeyedStopFinalizesFreshIntentAndReplaysStoredSnapshot(t *testing.T) {
	store, db := dependencyStore(t)
	putDependencyState(t, db, "stop", nil, Start(MergedTarget, ReadyMode))
	app := New(store)
	ctx := context.Background()
	key := "stop-receipt"
	request := contract.Cancellation{ExpectedVersion: "1", Reason: "Durable stop"}
	result, err := app.RequestStop(ctx, "up", "stop", request, Cancel, &key)
	if err != nil {
		t.Fatal(err)
	}
	original := string(responseJSON(t, result))
	var row storage.Execution
	if err := json.Unmarshal([]byte(original), &row); err != nil {
		t.Fatal(err)
	}
	state, err := readState(row.State)
	if err != nil || row.Version != 3 || state.Status != Cancelled || state.FinalOutput == nil {
		t.Fatal("fresh keyed stop did not finalize", row, err)
	}
	var snapshot string
	if err := db.QueryRow("SELECT response_json FROM request_receipts WHERE scope='cancel:up:stop' AND idempotency_key=?", key).Scan(&snapshot); err != nil {
		t.Fatal(err)
	}
	if snapshot != original {
		t.Fatal("stored receipt differs from the original finalized response", snapshot, original)
	}
	app.afterIntent = func() { t.Fatal("receipt replay attempted finalization") }
	for range 2 {
		result, err = app.RequestStop(ctx, "up", "stop", request, Cancel, &key)
		if err != nil || string(responseJSON(t, result)) != original {
			t.Fatal("replay did not return the original response", err)
		}
	}
}

func TestKeyedStopWithUnavailableFinalizerReplaysOriginalPendingSnapshot(t *testing.T) {
	store, db := dependencyStore(t)
	putDependencyState(t, db, "stop", nil, Start(MergedTarget, ReadyMode))
	app := New(store)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	holder, err := db.Conn(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Close()
	app.afterIntent = func() {
		if _, err := holder.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
			t.Fatal(err)
		}
	}
	key := "stop-pending-receipt"
	request := contract.Cancellation{ExpectedVersion: "1", Reason: "Durable stop"}
	result, err := app.RequestStop(ctx, "up", "stop", request, Cancel, &key)
	if _, release := holder.ExecContext(context.Background(), "ROLLBACK"); release != nil {
		t.Fatal(release)
	}
	if err != nil {
		t.Fatal(err)
	}
	original := string(responseJSON(t, result))
	app.afterIntent = nil
	if finished, err := app.FinalizeAttempt(context.Background(), "stop"); err != nil || finished == nil || finished.Version != 3 {
		t.Fatal("pending finalization did not resume", finished, err)
	}
	result, err = app.RequestStop(context.Background(), "up", "stop", request, Cancel, &key)
	if err != nil || string(responseJSON(t, result)) != original {
		t.Fatal("replay did not return the original pending response", err)
	}
}
