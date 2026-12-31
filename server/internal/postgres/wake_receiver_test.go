package postgres

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
)

type wakeTransport struct {
	created []application.WakeCreation
	fail    bool
}

func (d *wakeTransport) CreateWake(_ context.Context, creation application.WakeCreation) error {
	d.created = append(d.created, creation)
	if d.fail {
		return errors.New("deadline exceeded")
	}
	return nil
}

func TestStaleFirstMaintenanceTaskReservesStartupWork(t *testing.T) {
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
	due := now.Add(time.Hour)
	exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=$1", due.Unix())
	transport := &wakeTransport{}
	wake := application.MaintenanceWake{Generation: "0123456789abcdef0123456789abcdef", Startup: true}
	for range 2 {
		if err := app.ServeMaintenanceWake(ctx, wake, transport); err != nil {
			t.Fatal(err)
		}
		wake.Startup = false
	}
	if len(transport.created) != 1 || transport.created[0].Generation == wake.Generation ||
		!transport.created[0].Deadline.Equal(due) {
		t.Fatalf("expected one fresh wake for startup work: %+v", transport.created)
	}
}

func TestMaintenanceReceiverFlowDrainsAndHandsOff(t *testing.T) {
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
	setDue := func(due *int64) { exec(t, db, "UPDATE phalanx.report_finalizations SET due_at=$1", due) }
	transport := &wakeTransport{}
	serve := func(generation string, admission context.Context, budget time.Duration) error {
		t.Helper()
		bounded, cancel := context.WithTimeout(ctx, budget)
		defer cancel()
		return app.ServeMaintenanceWake(bounded, application.MaintenanceWake{Generation: generation, Admission: admission,
			Reserve: 5 * time.Second, UnitTimeout: 6 * time.Second}, transport)
	}
	open := context.Background()

	// An empty sweep acknowledges without creating anything.
	setDue(nil)
	if err := serve("", open, 30*time.Second); err != nil || len(transport.created) != 0 {
		t.Fatalf("idle sweep: %v %d", err, len(transport.created))
	}

	// A failed create is not acknowledged, and every retry repeats the same name.
	setDue(ptr(now.Add(time.Hour).Unix()))
	transport.fail = true
	for range 2 {
		if err := serve("", open, 30*time.Second); !errors.Is(err, application.ErrMaintenanceHandoff) {
			t.Fatalf("failed handoff acknowledged: %v", err)
		}
	}
	transport.fail = false
	if err := serve("", open, 30*time.Second); err != nil {
		t.Fatal(err)
	}
	if len(transport.created) != 3 || transport.created[0].Generation != transport.created[2].Generation ||
		!transport.created[0].Deadline.Equal(now.Add(time.Hour)) || !transport.created[2].Deadline.Equal(now.Add(time.Hour)) {
		t.Fatalf("handoff retries changed the wake: %+v", transport.created)
	}
	wake := transport.created[2]
	if err := serve("", open, 30*time.Second); err != nil || len(transport.created) != 3 {
		t.Fatalf("confirmed wake recreated: %v %d", err, len(transport.created))
	}

	// An early delivery retries; a delivery that cannot leave a handoff window fails
	// and releases its drain so the transport retry can claim it at once.
	if err := serve(wake.Generation, open, 30*time.Second); !errors.Is(err, application.ErrWakeTaskRetry) {
		t.Fatalf("early task: %v", err)
	}
	now = wake.Deadline
	if err := serve(wake.Generation, open, 2*time.Second); err == nil {
		t.Fatal("unbounded drain acknowledged")
	}
	drain, _, err := app.ClaimMaintenanceTask(ctx, wake.Generation)
	active := mustWake(t, drain, err)
	// Overlapping deliveries of the active wake are acknowledged no-ops.
	for _, generation := range []string{wake.Generation, ""} {
		if err := serve(generation, open, 30*time.Second); err != nil || len(transport.created) != 3 {
			t.Fatalf("overlapping delivery %q acted: %v", generation, err)
		}
	}
	if err := app.ReleaseMaintenanceDrain(ctx, *active); err != nil {
		t.Fatal(err)
	}

	// Shutdown admits no units but still hands the remaining work to a successor.
	setDue(ptr(now.Unix()))
	closed, stop := context.WithCancel(ctx)
	stop()
	if err := serve(wake.Generation, closed, 30*time.Second); err != nil {
		t.Fatalf("interrupted drain: %v", err)
	}
	if len(transport.created) != 4 || transport.created[3].Generation == wake.Generation ||
		!transport.created[3].Deadline.Equal(now) {
		t.Fatalf("interrupted drain did not hand off: %+v", transport.created)
	}
	successor := transport.created[3]
	if err := serve(wake.Generation, open, 30*time.Second); err != nil || len(transport.created) != 4 {
		t.Fatalf("replayed predecessor acted after confirmed handoff: %v", err)
	}

	// A completed drain with nothing left ends the chain; replays are stale no-ops.
	setDue(nil)
	if err := serve(successor.Generation, open, 30*time.Second); err != nil || len(transport.created) != 4 {
		t.Fatalf("final drain: %v %d", err, len(transport.created))
	}
	if err := serve(successor.Generation, open, 30*time.Second); err != nil || len(transport.created) != 4 {
		t.Fatalf("replayed final task: %v", err)
	}
	var generations int
	if err := db.QueryRow("SELECT count(*) FROM phalanx.maintenance_wake WHERE generation IS NOT NULL").Scan(&generations); err != nil || generations != 0 {
		t.Fatalf("finished chain left a wake: %d %v", generations, err)
	}
}
