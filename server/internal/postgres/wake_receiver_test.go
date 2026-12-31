package postgres

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/httpapi"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type wakeTransport struct {
	created []application.WakeCreation
	fail    bool
}

func maintenanceHTTPFixture(t *testing.T, now time.Time, dispatcher application.WakeDispatcher) (func(*application.App) *httpapi.Handler, func(*httpapi.Handler, string, int)) {
	t.Helper()
	const audience = "https://maintenance.example.test"
	task := httpapi.GoogleIdentity{Subject: "111111111111111111111", Email: "task@example.test"}
	scheduler := httpapi.GoogleIdentity{Subject: "222222222222222222222", Email: "scheduler@example.test"}
	signer, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	encode := base64.RawURLEncoding.EncodeToString
	jwks := fmt.Sprintf(`{"keys":[{"kid":"test","kty":"RSA","alg":"RS256","use":"sig","n":"%s","e":"%s"}]}`,
		encode(signer.N.Bytes()), encode(big.NewInt(int64(signer.E)).Bytes()))
	keys := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(jwks))
	}))
	t.Cleanup(keys.Close)
	token := func(identity httpapi.GoogleIdentity) string {
		t.Helper()
		claims, err := json.Marshal(map[string]any{"iss": "https://accounts.google.com", "aud": audience,
			"sub": identity.Subject, "email": identity.Email, "email_verified": true,
			"iat": now.Unix(), "exp": now.Add(time.Hour).Unix()})
		if err != nil {
			t.Fatal(err)
		}
		input := encode([]byte(`{"alg":"RS256","kid":"test"}`)) + "." + encode(claims)
		digest := sha256.Sum256([]byte(input))
		signature, err := rsa.SignPKCS1v15(rand.Reader, signer, crypto.SHA256, digest[:])
		if err != nil {
			t.Fatal(err)
		}
		return input + "." + encode(signature)
	}
	taskToken, sweepToken := token(task), token(scheduler)
	return func(app *application.App) *httpapi.Handler {
			return &httpapi.Handler{App: app, Admission: context.Background(), Maintenance: &httpapi.MaintenanceReceiver{
				Audience: audience, Queue: "projects/test/locations/test/queues/maintenance", Task: task, Scheduler: scheduler,
				Keys:       &httpapi.GoogleKeys{URL: keys.URL, Client: keys.Client(), Now: func() time.Time { return now }},
				Dispatcher: dispatcher, External: true,
			}}
		}, func(handler *httpapi.Handler, generation string, want int) {
			t.Helper()
			req := httptest.NewRequest(http.MethodPost, audience+httpapi.MaintenancePath, nil)
			if generation == "" {
				req.Header.Set("Authorization", "Bearer "+sweepToken)
			} else {
				req.Header.Set("Authorization", "Bearer "+taskToken)
				req.Header.Set("X-CloudTasks-TaskName", generation)
				req.Header.Set("X-CloudTasks-QueueName", "maintenance")
			}
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			if response.Code != want {
				t.Fatalf("maintenance delivery %q: got HTTP %d, want %d", generation, response.Code, want)
			}
		}
}

func TestMaintenanceSweepRecoversReportsAfterDeliveryStops(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	now := time.Unix(1_800_000_000, 0)
	start := func() *application.App {
		t.Helper()
		app := application.New(openWakeStore(t, dsn))
		app.Clock = func() time.Time { return now }
		if err := app.StartMaintenanceReconciliation(ctx, 10); err != nil {
			t.Fatal(err)
		}
		return app
	}
	first := start()
	const markdown = "# Durable report\n"
	revision := contract.Digest(markdown)
	state := application.Start(application.ReportTarget, application.ReadyMode)
	state.Stage, state.Status = application.ReportStorage, application.WaitingForExternal
	state.ReportDraft, state.PendingOutput = &revision, ptr(application.Completed)
	state.Wait = &application.Wait{Reason: "Store the final Markdown report", Trigger: "retry finalization"}
	text, err := contract.Canonical(state)
	if err != nil {
		t.Fatal(err)
	}
	if err := first.Store.Write(ctx, func(tx storage.Tx) error {
		if err := tx.Register("repo", "https://github.com/e/r", queryTime); err != nil {
			return err
		}
		for i := range 34 {
			id := fmt.Sprintf("report-%02d", i)
			if err := tx.InsertItem(storage.Item{ID: id, RepositoryID: "repo", Request: queryRequest, CreatedAt: queryTime}); err != nil {
				return err
			}
			if err := tx.InsertExecution(id, id, text, "{}", queryTime, "repo", 0, 0, nil); err != nil {
				return err
			}
			if err := tx.InsertDraft(id, revision, markdown); err != nil {
				return err
			}
			if err := tx.EnqueueFinalization(id, 1); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	exec(t, db, `CREATE FUNCTION phalanx.reject_poison_report() RETURNS trigger LANGUAGE plpgsql
		AS $$ BEGIN RAISE EXCEPTION 'synthetic report failure' USING ERRCODE='23514'; END $$`)
	exec(t, db, `CREATE TRIGGER reject_poison_report BEFORE DELETE ON phalanx.report_finalizations
		FOR EACH ROW WHEN (OLD.execution_id = phalanx.bytes('report-00'))
		EXECUTE FUNCTION phalanx.reject_poison_report()`)

	wake, err := first.ReserveMaintenanceWake(ctx)
	lost := mustWake(t, wake, err)
	if err := first.CompleteWakeCreation(ctx, *lost, true); err != nil {
		t.Fatal(err)
	}
	drain, _, err := first.ClaimMaintenanceTask(ctx, lost.Generation)
	abandoned := mustWake(t, drain, err)
	peer := start()
	transport := &wakeTransport{fail: true}
	newHandler, deliver := maintenanceHTTPFixture(t, now, transport)
	handler := newHandler(peer)
	assertCount := func(query string, want int) {
		t.Helper()
		var got int
		if err := db.QueryRow(query).Scan(&got); err != nil || got != want {
			t.Fatalf("%s: got %d, want %d (error %v)", query, got, want, err)
		}
	}
	const reports = "SELECT count(*) FROM phalanx.reports"
	assertPoison := func(wantFailures int, wantDue *int64) {
		t.Helper()
		var failures int
		var due *int64
		if err := db.QueryRow(`SELECT failures, due_at FROM phalanx.report_finalizations
			WHERE execution_id=phalanx.bytes('report-00')`).Scan(&failures, &due); err != nil ||
			failures != wantFailures || (due == nil) != (wantDue == nil) ||
			(due != nil && wantDue != nil && *due != *wantDue) {
			t.Fatalf("poison state: got failures=%d due=%v, want failures=%d due=%v (error %v)", failures, due, wantFailures, wantDue, err)
		}
	}
	now = now.Add(44 * time.Second)
	for _, generation := range []string{lost.Generation, ""} {
		deliver(handler, generation, http.StatusNoContent)
	}
	assertCount(reports, 0)
	if len(transport.created) != 0 {
		t.Fatal("duplicate delivery or sweep attempted a handoff while the claim was live")
	}

	now = now.Add(time.Second)
	deliver(handler, "", http.StatusServiceUnavailable)
	assertCount(reports, 31)
	assertPoison(1, ptr(now.Add(2*time.Second).Unix()))
	if err := first.ProcessMaintenanceFinalization(ctx, *abandoned, "report-32"); !errors.Is(err, application.ErrWakeDrainLost) {
		t.Fatalf("abandoned claimant could still write: %v", err)
	}

	// No task is delivered after queue exhaustion; sweeps must still advance SQL.
	deliver(handler, "", http.StatusServiceUnavailable)
	assertCount(reports, 33)
	assertPoison(1, ptr(now.Add(2*time.Second).Unix()))
	if len(transport.created) != 2 || !transport.created[0].Deadline.Equal(now) ||
		!transport.created[1].Deadline.Equal(now.Add(2*time.Second)) {
		t.Fatalf("incorrect immediate and delayed continuation: %+v", transport.created)
	}

	transport.fail = false
	for failure := 2; failure <= 5; failure++ {
		now = now.Add(time.Duration(1<<(failure-1)) * time.Second)
		deliver(handler, "", http.StatusNoContent)
		var next *int64
		if failure < 5 {
			next = ptr(now.Add(time.Duration(1<<failure) * time.Second).Unix())
			if !transport.created[len(transport.created)-1].Deadline.Equal(time.Unix(*next, 0)) {
				t.Fatal("handoff did not preserve the durable retry deadline")
			}
		}
		assertPoison(failure, next)
	}
	assertCount(reports, 33)
	assertCount(`SELECT count(*) FROM phalanx.transition_history
		WHERE event=phalanx.bytes('finalize') AND execution_id<>phalanx.bytes('report-00')`, 33)
	assertCount(`SELECT count(*) FROM phalanx.reports WHERE markdown=phalanx.bytes(E'# Durable report\n')`, 33)
	wakes := len(transport.created)
	peer = start()
	handler = newHandler(peer)
	for _, generation := range []string{lost.Generation, transport.created[wakes-1].Generation, "", ""} {
		deliver(handler, generation, http.StatusNoContent)
	}
	assertPoison(5, nil)
	assertCount("SELECT count(*) FROM phalanx.maintenance_wake WHERE generation IS NOT NULL", 0)
	if len(transport.created) != wakes {
		t.Fatal("stale tasks, a cold replica, or empty sweeps restarted the wake chain")
	}

	exec(t, db, "DROP TRIGGER reject_poison_report ON phalanx.report_finalizations")
	deliver(handler, "", http.StatusNoContent)
	assertPoison(5, nil)
	var version int
	if err := db.QueryRow("SELECT version FROM phalanx.executions WHERE id=phalanx.bytes('report-00')").Scan(&version); err != nil {
		t.Fatal(err)
	}
	request := contract.Versioned{ExpectedVersion: json.Number(strconv.Itoa(version))}
	key := "retry-poison-report"
	for range 2 {
		if _, err := peer.RetryFinalization(ctx, "report-00", "report-00", request, "owner", &key); err != nil {
			t.Fatal(err)
		}
	}
	assertCount("SELECT count(*) FROM phalanx.report_finalizations", 0)
	assertCount(`SELECT count(*) FROM phalanx.reports WHERE markdown=phalanx.bytes(E'# Durable report\n')`, 34)
	assertCount(`SELECT count(*) FROM phalanx.transition_history
		WHERE event=phalanx.bytes('finalize') AND execution_id=phalanx.bytes('report-00')
		AND phalanx.json_document(state_json)->>'status' = 'completed'`, 1)
	deliver(handler, "", http.StatusNoContent)
	if len(transport.created) != wakes {
		t.Fatal("retry replay or the subsequent empty sweep created a wake")
	}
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
