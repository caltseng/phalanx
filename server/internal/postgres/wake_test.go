package postgres

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/httpapi"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestMaintenanceWakeOfflineUpgradeAndRollback(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	prior := set[:len(set)-1]
	exec(t, db, "DROP TABLE phalanx.maintenance_wake")
	exec(t, db, "DELETE FROM phalanx.schema_migrations WHERE version=$1", len(set))
	if premature, err := Open(ctx, dsn, 2); err == nil {
		_ = premature.Close()
		t.Fatal("new runtime opened before offline migration")
	}
	seed := "UPDATE phalanx.dependency_audit SET cursor=phalanx.bytes('existing-page') WHERE id=1"
	exec(t, db, seed)
	version, err := Admin(ctx, db, "migrate")
	if err != nil || version.Version != len(set) || !version.Compatible {
		t.Fatalf("offline migration: %+v, %v", version, err)
	}
	store := openWakeStore(t, dsn)
	store.set = prior
	if err := store.Write(ctx, func(tx storage.Tx) error {
		cursor, err := tx.DependencyAuditCursor()
		if err != nil || cursor == nil || *cursor != "existing-page" {
			return fmt.Errorf("prior cursor lost: %v %v", cursor, err)
		}
		return tx.SetDependencyAuditCursor(nil)
	}); err != nil {
		t.Fatalf("prior build could not resume existing maintenance: %v", err)
	}
	if err := application.New(store).StartReconciliation(ctx); err != nil {
		t.Fatal(err)
	}
	var rows int
	if err := db.QueryRow("SELECT count(*) FROM phalanx.maintenance_wake WHERE requested_epoch=0 AND generation IS NULL").Scan(&rows); err != nil || rows != 1 {
		t.Fatalf("local startup used or lost the dormant control row: %d %v", rows, err)
	}
}

func openWakeStore(t *testing.T, dsn string) *Store {
	t.Helper()
	store, err := Open(context.Background(), dsn, 4)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	return store
}

func mustWake[T any](t *testing.T, value *T, err error) *T {
	t.Helper()
	if err != nil || value == nil {
		t.Fatalf("expected committed wake result: %v", err)
	}
	return value
}

type wakeSink func(context.Context, application.WakeCreation) error

func (sink wakeSink) CreateWake(ctx context.Context, creation application.WakeCreation) error {
	return sink(ctx, creation)
}

type firstHeaderRecorder struct {
	*httptest.ResponseRecorder
	beforeHeader func()
}

func (r firstHeaderRecorder) WriteHeader(status int) {
	r.beforeHeader()
	r.ResponseRecorder.WriteHeader(status)
}

func TestMaintenanceProducerPublishesCommittedOperatorRetryBeforeResponse(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	store := openWakeStore(t, dsn)
	app := application.New(store)
	now := time.Unix(1_800_000_000, 0)
	app.Clock = func() time.Time { return now }
	if err := store.Write(context.Background(), seedQueries); err != nil {
		t.Fatal(err)
	}
	exec(t, db, "UPDATE phalanx.executions SET state_json=$1 WHERE id='execution'",
		`{"stage":"development","status":"waiting_for_external","target":"checked_in","publication_mode":"ready","pending_output":"failed","final_output":null}`)
	exec(t, db, "UPDATE phalanx.report_finalizations SET failures=5, due_at=NULL")
	exec(t, db, "INSERT INTO phalanx.reports (execution_id, markdown) VALUES ('execution', '# Conflicting report')")

	calls := 0
	sink := wakeSink(func(ctx context.Context, wake application.WakeCreation) error {
		calls++
		var due int64
		err := db.QueryRowContext(ctx, "SELECT due_at FROM phalanx.report_finalizations WHERE execution_id='execution'").Scan(&due)
		if err != nil || due <= now.Unix() || wake.Deadline.Unix() != due {
			t.Errorf("wake does not match the committed retry deadline: %v, due %d, wake %+v", err, due, wake)
		}
		return errors.New("synthetic task creation failure")
	})
	handler := &httpapi.Handler{App: app, Owner: "test-owner", Maintenance: &httpapi.MaintenanceReceiver{External: true, Dispatcher: sink}}
	r := httptest.NewRequest(http.MethodPost, "http://localhost/operator/api/items/item/executions/execution/retry-finalization",
		strings.NewReader(`{"expected_version":1}`))
	r.Header.Set("Authorization", "Bearer test-owner")
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Origin", "http://localhost")
	response := firstHeaderRecorder{httptest.NewRecorder(), func() {
		if calls != 1 {
			t.Errorf("wrote the response before the wake handoff: got %d creates", calls)
		}
	}}
	handler.ServeHTTP(response, r)
	if response.Code != http.StatusOK || !strings.Contains(response.Body.String(), "waiting_for_external") {
		t.Fatalf("wake failure changed operator response: %d %s", response.Code, response.Body)
	}
}

func TestMaintenanceProducerBurstAndStartup(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	store := openWakeStore(t, dsn)
	app := application.New(store)
	now := time.Unix(1_800_000_000, 0)
	app.Clock = func() time.Time { return now }
	if err := store.Write(ctx, seedQueries); err != nil {
		t.Fatal(err)
	}
	exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=$1", now.Add(time.Hour).Unix())

	created := make(chan application.WakeCreation, 1002)
	sink := wakeSink(func(_ context.Context, creation application.WakeCreation) error {
		created <- creation
		return nil
	})
	receiver := &httpapi.MaintenanceReceiver{External: true, Dispatcher: sink}
	receiver.HintStartup()
	handler := &httpapi.Handler{App: app, Maintenance: receiver}
	health := httptest.NewRecorder()
	handler.ServeHTTP(health, httptest.NewRequest(http.MethodGet, "/health", nil))
	if health.Code != http.StatusOK || len(created) != 1 {
		t.Fatalf("first health response did not publish startup work: status %d, tasks %d", health.Code, len(created))
	}

	var burst sync.WaitGroup
	for range 1000 {
		burst.Go(func() {
			if err := app.PublishMaintenanceHint(ctx, sink); err != nil {
				t.Error(err)
			}
		})
	}
	burst.Wait()
	if len(created) != 1 {
		t.Fatalf("burst queued %d tasks; want one", len(created))
	}
	later := <-created
	earlier := now.Add(time.Minute)
	exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=$1", earlier.Unix())
	if err := app.PublishMaintenanceHint(ctx, sink); err != nil || len(created) != 1 {
		t.Fatalf("earlier deadline: %v, queued %d successors", err, len(created))
	}
	next := <-created
	if next.Generation == later.Generation || !next.Deadline.Equal(earlier) {
		t.Fatalf("earlier wake did not supersede deadline: %+v", next)
	}
	exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=NULL")
	for _, generation := range []string{later.Generation, "", next.Generation} {
		if err := app.ServeMaintenanceWake(ctx, application.MaintenanceWake{Generation: generation}, sink); err != nil || len(created) != 0 {
			t.Fatalf("stale/empty wake: %v, queued %d successors", err, len(created))
		}
	}
}

func TestMaintenanceWakeReplicasAndCrashBoundaries(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	store, other := openWakeStore(t, dsn), openWakeStore(t, dsn)
	first, second := application.New(store), application.New(other)
	now := time.Unix(1_800_000_000, 0)
	first.Clock, second.Clock = func() time.Time { return now }, func() time.Time { return now }
	if err := store.Write(ctx, seedQueries); err != nil {
		t.Fatal(err)
	}
	setDue := func(due *int64) {
		exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=$1", due)
	}
	setDue(ptr(now.Add(time.Hour).Unix()))

	var replicas sync.WaitGroup
	created := make(chan *application.WakeCreation, 32)
	for i := range 32 {
		replicas.Go(func() {
			app := []*application.App{first, second}[i%2]
			reservation, err := app.ReserveMaintenanceWake(ctx)
			if err != nil {
				t.Error(err)
			}
			if reservation != nil {
				created <- reservation
			}
		})
	}
	replicas.Wait()
	if len(created) != 1 {
		t.Fatalf("concurrent reservations: %d", len(created))
	}
	later := <-created
	if !later.Deadline.Equal(now.Add(time.Hour)) {
		t.Fatalf("future deadline: %s", later.Deadline)
	}
	now = now.Add(5 * time.Second) // Creator disappeared after reserving.
	value, err := second.ReserveMaintenanceWake(ctx)
	retry := mustWake(t, value, err)
	if retry.Generation != later.Generation {
		t.Fatal("ambiguous create changed the name")
	}
	if err := first.CompleteWakeCreation(ctx, *later, true); err != nil {
		t.Fatal(err)
	}
	if err := second.CompleteWakeCreation(ctx, *retry, false); err != nil {
		t.Fatal(err)
	}
	value, err = first.ReserveMaintenanceWake(ctx)
	if mustWake(t, value, err).Generation != later.Generation {
		t.Fatal("expired creator acknowledged the retry")
	}

	setDue(ptr(now.Unix()))
	store.commit = func(ctx context.Context, conn *sql.Conn) error {
		if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
			return err
		}
		return errors.New("lost reservation commit response")
	}
	value, err = first.ReserveMaintenanceWake(ctx)
	store.commit = nil
	var unknown *storage.UnknownCommit
	if value != nil || !errors.As(err, &unknown) {
		t.Fatalf("uncertain commit escaped to transport: %v %v", value, err)
	}
	if drain, create, err := second.ClaimMaintenanceTask(ctx, later.Generation); drain != nil || create != nil || err != nil {
		t.Fatalf("superseded task acted on the database: %v %v %v", drain, create, err)
	}
	drain, handoff, err := second.ClaimMaintenanceSweep(ctx)
	active := mustWake(t, drain, err)
	if handoff != nil {
		t.Fatal("sweep tried to create a task instead of claiming due work")
	}
	if blocked, create, err := first.ClaimMaintenanceSweep(ctx); blocked != nil || create != nil || err != nil {
		t.Fatalf("sweep bypassed a live drain: %v %v %v", blocked, create, err)
	}
	now = now.Add(45 * time.Second)
	drain, _, err = first.ClaimMaintenanceSweep(ctx)
	recovered := mustWake(t, drain, err)
	if _, err := second.FinishMaintenanceDrain(ctx, *active); !errors.Is(err, application.ErrWakeDrainLost) {
		t.Fatalf("expired drain could finish: %v", err)
	}
	if err := second.ProcessMaintenanceFinalization(ctx, *active, "execution"); !errors.Is(err, application.ErrWakeDrainLost) {
		t.Fatalf("expired drain could write: %v", err)
	}
	setDue(ptr(now.Add(20 * time.Second).Unix()))
	store.commit = func(context.Context, *sql.Conn) error {
		return errors.New("connection lost before finish commit")
	}
	value, err = first.FinishMaintenanceDrain(ctx, *recovered)
	store.commit = nil
	if value != nil || !errors.As(err, &unknown) {
		t.Fatalf("aborted finish escaped to transport: %v %v", value, err)
	}
	value, err = first.FinishMaintenanceDrain(ctx, *recovered)
	successor := mustWake(t, value, err)
	if !successor.Deadline.Equal(now.Add(20 * time.Second)) {
		t.Fatal("finish did not rescan newly committed work")
	}
	if drain, create, err := second.ClaimMaintenanceTask(ctx, successor.Generation); drain != nil || create != nil || !errors.Is(err, application.ErrWakeTaskRetry) {
		t.Fatalf("early task did not retry without a successor: %v %v %v", drain, create, err)
	}
	now = successor.Deadline
	drain, _, err = second.ClaimMaintenanceTask(ctx, successor.Generation)
	task := mustWake(t, drain, err)
	if duplicate, create, err := first.ClaimMaintenanceTask(ctx, successor.Generation); duplicate != nil || create != nil || err != nil {
		t.Fatalf("duplicate task acted on active wake: %v %v %v", duplicate, create, err)
	}
	if err := second.ReleaseMaintenanceDrain(ctx, *task); err != nil {
		t.Fatal(err)
	}
	drain, _, err = first.ClaimMaintenanceTask(ctx, successor.Generation)
	replay := mustWake(t, drain, err)
	setDue(ptr(now.Add(time.Minute).Unix()))
	value, err = first.FinishMaintenanceDrain(ctx, *replay)
	future := mustWake(t, value, err)
	if drain, create, err := second.ClaimMaintenanceTask(ctx, successor.Generation); drain != nil || create != nil || !errors.Is(err, application.ErrWakeTaskRetry) {
		t.Fatalf("predecessor bypassed the creator lease: %v %v %v", drain, create, err)
	}
	if err := first.CompleteWakeCreation(ctx, *future, false); err != nil {
		t.Fatal(err)
	}
	drain, value, err = second.ClaimMaintenanceTask(ctx, successor.Generation)
	retried := mustWake(t, value, err)
	if drain != nil || retried.Generation != future.Generation || !retried.Deadline.Equal(future.Deadline) {
		t.Fatal("predecessor did not retry the same successor without claiming a drain")
	}
	if err := second.CompleteWakeCreation(ctx, *retried, true); err != nil {
		t.Fatal(err)
	}
	if drain, create, err := first.ClaimMaintenanceTask(ctx, successor.Generation); drain != nil || create != nil || err != nil {
		t.Fatalf("predecessor acted after confirmed handoff: %v %v %v", drain, create, err)
	}
	now = future.Deadline
	drain, _, err = first.ClaimMaintenanceTask(ctx, future.Generation)
	replay = mustWake(t, drain, err)
	setDue(nil) // Stalls must not keep the wake chain alive.
	if next, err := first.FinishMaintenanceDrain(ctx, *replay); next != nil || err != nil {
		t.Fatalf("stalled job spawned a successor: %v %v", next, err)
	}
	if stale, create, err := second.ClaimMaintenanceTask(ctx, future.Generation); stale != nil || create != nil || err != nil {
		t.Fatalf("finished generation acted: %v %v %v", stale, create, err)
	}

	setDue(ptr(now.Unix()))
	value, err = first.ReserveMaintenanceWake(ctx)
	lost := mustWake(t, value, err)
	if err := first.CompleteWakeCreation(ctx, *lost, true); err != nil {
		t.Fatal(err)
	}
	now = now.Add(59 * time.Second)
	if next, err := second.ReserveMaintenanceWake(ctx); next != nil || err != nil {
		t.Fatalf("replaced a pending task before the lost-wake grace: %v %v", next, err)
	}
	now = now.Add(time.Second)
	value, err = second.ReserveMaintenanceWake(ctx)
	if mustWake(t, value, err).Generation == lost.Generation {
		t.Fatal("lost reservation retained after the grace period")
	}
}

func TestMaintenanceAuditEpochsPreserveCursorAndRotateRestore(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	store := openWakeStore(t, dsn)
	first, second := application.New(store), application.New(openWakeStore(t, dsn))
	if err := store.Write(ctx, func(tx storage.Tx) error {
		if err := seedQueries(tx); err != nil {
			return err
		}
		if err := tx.DeleteFinalization("execution"); err != nil {
			return err
		}
		for i := range 70 {
			item := fmt.Sprintf("wait-%03d", i)
			if err := tx.InsertItem(storage.Item{ID: item, RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime}); err != nil {
				return err
			}
			if err := tx.InsertExecution(item, item, queryState, "{}", queryTime, "repo", 0, 0, nil); err != nil {
				return err
			}
			if err := tx.InsertLink(item, storage.Link{UpstreamID: "upstream", Milestone: "checked_in"}); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	check := func(started int64, cursor string) {
		t.Helper()
		if err := store.Read(ctx, func(tx storage.Tx) error {
			wake, err := tx.MaintenanceWake()
			if err != nil {
				return err
			}
			got, err := tx.DependencyAuditCursor()
			if err != nil || wake.StartedEpoch != started ||
				(cursor == "" && got != nil) || (cursor != "" && (got == nil || *got != cursor)) {
				return fmt.Errorf("audit page mismatch for epoch %d / %q: state=%+v cursor=%v error=%v", started, cursor, wake, got, err)
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	start := func(app *application.App, epoch int64) {
		t.Helper()
		if err := app.StartMaintenanceReconciliation(ctx, epoch); err != nil {
			t.Fatal(err)
		}
	}
	var replicas sync.WaitGroup
	for _, app := range []*application.App{first, second} {
		replicas.Go(func() {
			if err := app.StartMaintenanceReconciliation(ctx, 10); err != nil {
				t.Error(err)
			}
		})
	}
	replicas.Wait()
	check(10, "wait-030")
	value, err := first.ReserveMaintenanceWake(ctx)
	old := mustWake(t, value, err)
	drain, _, err := first.ClaimMaintenanceTask(ctx, old.Generation)
	oldDrain := mustWake(t, drain, err)
	// Simulate restoring an older snapshot whose wait behind the cursor needs repair.
	exec(t, db, "UPDATE phalanx.executions SET dependency_wait_json=NULL WHERE id=phalanx.bytes('wait-000')")
	start(second, 11)
	start(first, 12)
	start(first, 10)
	check(10, "wait-030")
	if stale, create, err := first.ClaimMaintenanceTask(ctx, old.Generation); stale != nil || create != nil || err != nil {
		t.Fatalf("pre-restore delivery acted: %v %v %v", stale, create, err)
	}
	if err := first.ProcessMaintenanceAudit(ctx, *oldDrain); !errors.Is(err, application.ErrWakeDrainLost) {
		t.Fatalf("pre-restore claim could write: %v", err)
	}
	for _, page := range []struct {
		epoch  int64
		cursor string
	}{
		{10, "wait-062"}, {10, ""},
		{11, "wait-030"}, {11, "wait-062"}, {11, ""},
		{12, "wait-030"}, {12, "wait-062"}, {12, ""},
	} {
		drain, _, err := second.ClaimMaintenanceSweep(ctx)
		claim := mustWake(t, drain, err)
		if err := second.ProcessMaintenanceAudit(ctx, *claim); err != nil {
			t.Fatal(err)
		}
		if _, err := second.FinishMaintenanceDrain(ctx, *claim); err != nil {
			t.Fatal(err)
		}
		check(page.epoch, page.cursor)
		start(first, 12)
		check(page.epoch, page.cursor)
	}
	var repaired bool
	if err := db.QueryRow("SELECT dependency_wait_json IS NOT NULL FROM phalanx.executions WHERE id=phalanx.bytes('wait-000')").Scan(&repaired); err != nil || !repaired {
		t.Fatalf("stale wait behind the restored cursor not repaired: %v %v", repaired, err)
	}
	if drain, creation, err := first.ClaimMaintenanceSweep(ctx); drain != nil || creation != nil || err != nil {
		t.Fatalf("empty sweep restarted the audit: %v %v %v", drain, creation, err)
	}
}
