package httpapi

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func TestExecutionPagesFlushAndContinueAfterSectionTimeout(t *testing.T) {
	app, path := fixtureAppDatabase(t)
	db := testdb.Open(t, path)
	if _, err := db.Exec(`INSERT INTO dispatch_settings VALUES (1,0,2,1);
		INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA')`); err != nil {
		t.Fatal(err)
	}
	start := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	now := start.Add(5 * time.Minute)
	app.Clock = func() time.Time { return now }
	if err := app.Store.Write(t.Context(), func(tx storage.Tx) error {
		return tx.InsertCaptain("captain", "native-captain", "charter", `{"repositories":{}}`, start.Format(time.RFC3339), nil)
	}); err != nil {
		t.Fatal(err)
	}
	res := httptest.NewRecorder()
	reads := 0
	app.Store = &captainActivityCountingStore{Store: app.Store, afterRead: func(ctx context.Context) error {
		if _, bounded := ctx.Deadline(); !bounded {
			return nil
		}
		reads++
		if reads != 2 {
			return nil
		}
		if !res.Flushed || !strings.Contains(res.Body.String(), `"section":"open","status":200`) {
			t.Fatal("Open was not flushed before the second section")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(5 * time.Second):
			t.Fatal("the slow section did not time out")
			return nil
		}
	}}
	handler := &Handler{App: app, Runner: "runner", Logger: slog.Default()}
	query := url.Values{
		"open": {"kind=open"}, "awaiting": {"kind=closed&closed_view=awaiting_merge"},
		"closed": {"kind=closed&closed_view=recent"},
	}
	req := httptest.NewRequest(http.MethodGet, "/v1/operator/execution-pages?"+query.Encode(), nil)
	req.Header.Set("Authorization", "Bearer runner")
	req.Header.Set("X-Phalanx-Captain-ID", "captain")
	handler.ServeHTTP(res, req)
	if res.Code != 200 || reads != 3 {
		t.Fatalf("response = %d, reads = %d: %s", res.Code, reads, res.Body)
	}
	decoder := json.NewDecoder(res.Body)
	for _, want := range []struct {
		Section string
		Status  int
	}{{"open", 200}, {"awaiting", 503}, {"closed", 200}} {
		got := want
		got.Section, got.Status = "", 0
		if err := decoder.Decode(&got); err != nil || got != want {
			t.Fatalf("stream record = %+v (%v), want %+v", got, err, want)
		}
	}
	if err := app.Store.Read(t.Context(), func(tx storage.Tx) error {
		captain, err := tx.Captain("captain")
		if err == nil {
			at, parseErr := time.Parse(time.RFC3339Nano, captain.HeartbeatAt)
			if parseErr != nil || !at.Equal(now) {
				t.Errorf("Captain heartbeat = %q, want %s", captain.HeartbeatAt, now)
			}
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func TestCaptainActivityKeepsOnlyTheActingCaptainLive(t *testing.T) {
	app := fixtureApp(t)
	handler := &Handler{App: app, Owner: "owner", Runner: "runner"}
	ctx := context.Background()
	start := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	now := start
	app.Clock = func() time.Time { return now }
	request := func(method, path, body, token, id, session string, status int) string {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("X-Phalanx-Captain-ID", id)
		req.Header.Set("X-Phalanx-Captain-Session", session)
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		if res.Code != status || res.Header().Get("X-Phalanx-Liveness") != "" {
			t.Fatalf("%s %s: %d %s", method, path, res.Code, res.Body)
		}
		return res.Body.String()
	}
	for _, id := range []string{"captain", "peer"} {
		if err := app.Store.Write(ctx, func(tx storage.Tx) error {
			return tx.InsertCaptain(id, "native-"+id, "charter", `{"repositories":{}}`, "2026-12-14T12:00:00.000000+00:00", nil)
		}); err != nil {
			t.Fatal(err)
		}
	}
	captainPath := "/v1/captains/captain"
	heartbeat := `{"charter_revision":"charter","state":"active","wake_count":2,"compaction_count":3,` +
		`"next_wake_seconds":1800,"focus":["focus-item"],"sessions":[{"id":"native-child","name":"child"}]}`
	request("PUT", captainPath, heartbeat, "runner", "peer", "", 200)
	read := func(id string) storage.Captain {
		t.Helper()
		var row storage.Captain
		if err := app.Store.Read(ctx, func(tx storage.Tx) error {
			var err error
			row, err = tx.Captain(id)
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return row
	}
	initial, peer := read("captain"), read("peer")
	itemJSON := request("POST", "/v1/items", `{"repository_id":"fixture","goal":"Test attribution"}`, "owner", "", "", 201)
	var item struct{ ID string }
	if err := json.Unmarshal([]byte(itemJSON), &item); err != nil || item.ID == "" {
		t.Fatalf("intake: %s (%v)", itemJSON, err)
	}

	for _, call := range []struct {
		minutes                                time.Duration
		method, path, body, token, id, session string
		status                                 int
	}{
		{10, "GET", captainPath, "", "runner", "captain", "", 200},
		{20, "POST", "/v1/items/" + item.ID + "/captain-actions",
			`{"captain_id":"captain","action":"coordinated","reason":"Kept working"}`, "runner", "peer", "", 201},
		{30, "GET", "/v1/session-archives?session_id=archive-target", "", "runner", "", "native-captain", 200},
		{40, "PUT", "/v1/session-archives",
			`{"session_id":"archive-target","reported_by":"native-captain","outcome":"refused","reason":"Not owned"}`, "runner", "", "native-captain", 200},
		{50, "POST", "/v1/items", `{"repository_id":"fixture","goal":"Captain intake"}`, "owner", "captain", "", 201},
	} {
		now = start.Add(call.minutes * time.Minute)
		request(call.method, call.path, call.body, call.token, call.id, call.session, call.status)
		got := read("captain")
		if at, err := time.Parse(time.RFC3339Nano, got.HeartbeatAt); err != nil || !at.Equal(now) {
			t.Fatalf("%s %s: heartbeat = %q, want %s", call.method, call.path, got.HeartbeatAt, now)
		}
		got.HeartbeatAt = initial.HeartbeatAt
		if !reflect.DeepEqual(got, initial) || !reflect.DeepEqual(read("peer"), peer) {
			t.Fatal("activity changed state other than the acting Captain's timestamp")
		}
	}
	// At 35 minutes after activity, the preserved 30-minute wake plus grace
	// still applies; even without the peer, an ordinary heartbeat would be stale.
	now = start.Add(85 * time.Minute)
	current := request("GET", "/v1/captains/current", "", "runner", "", "", 200)
	var state struct{ Captain *struct{ ID string } }
	if err := json.Unmarshal([]byte(current), &state); err != nil || state.Captain == nil || state.Captain.ID != "captain" {
		t.Fatalf("current Captain = %s (%v)", current, err)
	}
	active := read("captain")
	request("GET", captainPath, "", "runner", "", "", 200)
	request("GET", captainPath, "", "bad-token", "captain", "", 401)
	request("POST", "/v1/items", `{"repository_id":"fixture","goal":"Refused intake"}`, "runner", "captain", "", 403)
	request("POST", "/v1/items", `{}`, "owner", "captain", "", 422)
	if !reflect.DeepEqual(read("captain"), active) {
		t.Fatal("unattributed and unsuccessful requests must not refresh liveness")
	}

	request("PUT", captainPath, `{"charter_revision":"charter","state":"ended","wake_count":2}`, "runner", "", "", 200)
	ended := read("captain")
	now = now.Add(time.Minute)
	request("GET", captainPath, "", "runner", "captain", "", 200)
	request("GET", "/v1/session-archives?session_id=archive-target", "", "runner", "", "native-captain", 200)
	if ended.State != "ended" || !reflect.DeepEqual(read("captain"), ended) {
		t.Fatal("successful activity changed an ended Captain")
	}
}

type captainActivityCountingStore struct {
	storage.Store
	writes    atomic.Int32
	afterRead func(context.Context) error
}

func (s *captainActivityCountingStore) Read(ctx context.Context, read func(storage.Tx) error) error {
	if err := s.Store.Read(ctx, read); err != nil {
		return err
	}
	if s.afterRead != nil {
		return s.afterRead(ctx)
	}
	return nil
}

func (s *captainActivityCountingStore) Write(ctx context.Context, write func(storage.Tx) error) error {
	s.writes.Add(1)
	return s.Store.Write(ctx, write)
}

func TestCaptainActivityWriteFloorAndStaleRecovery(t *testing.T) {
	app := fixtureApp(t)
	handler := &Handler{App: app, Runner: "runner"}
	start := time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)
	now := start
	app.Clock = func() time.Time { return now }
	ref := "ghapp://sessions/01234567-abcd-4567-89ab-0123456789ab"
	if err := app.Store.Write(context.Background(), func(tx storage.Tx) error {
		return tx.InsertCaptain("captain", ref, "charter", `{"repositories":{}}`, start.Format(time.RFC3339), nil)
	}); err != nil {
		t.Fatal(err)
	}
	store := &captainActivityCountingStore{Store: app.Store}
	app.Store = store
	get := func(path, session string) string {
		t.Helper()
		req := httptest.NewRequest("GET", path, nil)
		req.Header.Set("Authorization", "Bearer runner")
		req.Header.Set("X-Phalanx-Captain-Session", session)
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		if res.Code != 200 || res.Header().Get("X-Phalanx-Liveness") != "" {
			t.Fatalf("GET %s: %d %s", path, res.Code, res.Body)
		}
		return res.Body.String()
	}
	read := func() application.CaptainView {
		t.Helper()
		var view application.CaptainView
		if err := json.Unmarshal([]byte(get("/v1/captains/captain", "")), &view); err != nil {
			t.Fatal(err)
		}
		return view
	}
	ref = "ghapp://sessions/01234567-ABCD-4567-89AB-0123456789AB"
	currentPath := "/v1/captains/current?session_ref=" + ref
	now = start.Add(59 * time.Second)
	if body := get(currentPath, ref); store.writes.Load() != 0 || !strings.Contains(body, `"status":"routable"`) {
		t.Fatalf("fresh scoped GET: %d writes, %s", store.writes.Load(), body)
	}
	refreshAt := start.Add(time.Minute)
	for i := range 12 {
		now = refreshAt.Add(time.Duration(i) * time.Second)
		get(currentPath, ref)
	}
	assertHeartbeat := func(writes int32, at time.Time) {
		t.Helper()
		view := read()
		heartbeat, err := time.Parse(time.RFC3339Nano, view.HeartbeatAt)
		if store.writes.Load() != writes || err != nil || !heartbeat.Equal(at) || !view.Live || view.Stale {
			t.Fatalf("want %d writes and live heartbeat at %s; got %d writes, heartbeat %q, live=%t stale=%t",
				writes, at, store.writes.Load(), view.HeartbeatAt, view.Live, view.Stale)
		}
	}
	assertHeartbeat(1, refreshAt)

	now = refreshAt.Add(16 * time.Minute)
	if view := read(); view.Live || !view.Stale {
		t.Fatalf("Captain should be stale before renewed activity: live=%t stale=%t", view.Live, view.Stale)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	var arrivals atomic.Int32
	bothRead := make(chan struct{})
	store.afterRead = func(ctx context.Context) error {
		if arrivals.Add(1) == 2 {
			close(bothRead)
		}
		select {
		case <-bothRead:
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	errors := make(chan error, 2)
	for range 2 {
		go func() { errors <- app.CaptainActivity(ctx, "", ref) }()
	}
	for range 2 {
		if err := <-errors; err != nil {
			t.Error(err)
		}
	}
	store.afterRead = nil
	assertHeartbeat(2, now)
}

func TestIntakeWritesReceiptBytesOnFirstResponseAndReplay(t *testing.T) {
	app := fixtureApp(t)
	handler := &Handler{App: app, Owner: "owner", Runner: "runner"}
	var first string
	for range 2 {
		request := httptest.NewRequest("POST", "/v1/items", strings.NewReader(
			`{"repository_id":"fixture","goal":"<>&\u00e9","context_links":["1e0"]}`))
		request.Header.Set("Authorization", "Bearer owner")
		request.Header.Set("Idempotency-Key", "wire-once")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		if response.Code != http.StatusCreated {
			t.Fatal(response.Code, response.Body.String())
		}
		if first == "" {
			first = response.Body.String()
		}
		if response.Body.String() != first {
			t.Fatal("replay changed response bytes")
		}
		if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
			receipt, err := tx.Receipt("intake", "wire-once")
			if err == nil && receipt.Response != first {
				t.Fatal("HTTP did not write the stored receipt bytes")
			}
			return err
		}); err != nil {
			t.Fatal(err)
		}
	}
}

func fixtureApp(t *testing.T) *application.App {
	app, _ := fixtureAppDatabase(t)
	return app
}

func fixtureAppDatabase(t *testing.T) (*application.App, string) {
	t.Helper()
	path, db := testdb.New(t)
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := store.Close(); err != nil {
			t.Error(err)
		}
	})
	app := application.New(store)
	if _, err := app.Register(context.Background(), contract.Registration{ID: "fixture", Remote: "https://github.com/example/fixture.git"}); err != nil {
		t.Fatal(err)
	}
	return app, path
}

func deadline(t *testing.T, ch <-chan struct{}) {
	t.Helper()
	select {
	case <-ch:
	case <-time.After(5 * time.Second):
		t.Fatal("barrier deadline exceeded")
	}
}

func TestDisconnectWhileDispatchedWaitingForAdmissionDoesNotCancelMutation(t *testing.T) {
	app := fixtureApp(t)
	idCalls := 0
	app.ID = func() (string, error) {
		idCalls++
		return fmt.Sprintf("%032x", idCalls), nil
	}
	held := make(chan struct{})
	release := make(chan struct{})
	holderDone := make(chan error, 1)
	go func() {
		holderDone <- app.Store.Write(context.Background(), func(storage.Tx) error {
			close(held)
			<-release
			return nil
		})
	}()
	deadline(t, held)
	dispatched := make(chan struct{})
	finished := make(chan struct{})
	handler := &Handler{App: app, Owner: "synthetic-owner", Runner: "synthetic-runner",
		dispatch: func() { close(dispatched) }}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handler.ServeHTTP(w, r)
		close(finished)
	}))
	defer server.Close()
	ctx, cancel := context.WithCancel(context.Background())
	request, err := http.NewRequestWithContext(ctx, "POST", server.URL+"/v1/items", strings.NewReader(`{"repository_id":"fixture","goal":"Disconnect"}`))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Authorization", "Bearer synthetic-owner")
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Idempotency-Key", "lost-reply")
	clientDone := make(chan error, 1)
	go func() {
		response, err := server.Client().Do(request)
		if response != nil {
			io.Copy(io.Discard, response.Body)
			response.Body.Close()
		}
		clientDone <- err
	}()
	deadline(t, dispatched)
	cancel()
	if err := <-clientDone; !errors.Is(err, context.Canceled) {
		t.Fatal("caller did not disconnect", err)
	}
	close(release)
	if err := <-holderDone; err != nil {
		t.Fatal(err)
	}
	deadline(t, finished)
	key := "lost-reply"
	body := contract.Intake{RepositoryID: "fixture", Goal: "Disconnect", Target: "checked_in", ContextLinks: []string{}, AcceptanceCriteria: []string{}, Dependencies: []contract.Prerequisite{}, Priority: "normal", PublicationMode: "ready"}
	replayed, err := app.Intake(context.Background(), body, &key)
	if err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		receipt, err := tx.Receipt("intake", key)
		if err == nil && string(replayed.(application.EncodedResponse).JSON) != receipt.Response {
			t.Fatal("retry did not preserve receipt")
		}
		return err
	}); err != nil || idCalls != 2 {
		t.Fatal("committed receipt not reconcilable", err)
	}
}

func TestExplicitInterruptionWaitingForAdmissionDoesNotCommit(t *testing.T) {
	app := fixtureApp(t)
	held := make(chan struct{})
	release := make(chan struct{})
	done := make(chan error, 1)
	go func() {
		done <- app.Store.Write(context.Background(), func(storage.Tx) error {
			close(held)
			<-release
			return nil
		})
	}()
	deadline(t, held)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	request := contract.Intake{RepositoryID: "fixture", Goal: "Interrupted", Target: "checked_in", Priority: "normal", PublicationMode: "ready"}
	key := "interrupted"
	if _, err := app.Intake(ctx, request, &key); !errors.Is(err, context.Canceled) {
		t.Fatal("explicit interruption was detached", err)
	}

	close(release)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		_, err := tx.Receipt("intake", key)
		if err != storage.ErrNotFound {
			t.Fatal("interrupted operation wrote a receipt", err)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestAdmissionRefusalsKeepWorkerIndependentResponsesAndRecover(t *testing.T) {
	app := fixtureApp(t)
	held, release := make(chan struct{}), make(chan struct{})
	holderDone := make(chan error, 1)
	go func() {
		holderDone <- app.Store.Write(context.Background(), func(storage.Tx) error {
			close(held)
			<-release
			return nil
		})
	}()
	deadline(t, held)
	unblock := sync.OnceFunc(func() {
		close(release)
		if err := <-holderDone; err != nil {
			t.Error(err)
		}
	})
	defer unblock()
	handler := &Handler{App: app, Owner: "owner", Runner: "runner"}
	server := httptest.NewServer(handler)
	defer server.Close()
	post := func() (*http.Response, error) {
		request, err := http.NewRequest("POST", server.URL+"/v1/items",
			strings.NewReader(`{"repository_id":"fixture","goal":"Admission refusal recovery"}`))
		if err != nil {
			return nil, err
		}
		request.Header.Set("Authorization", "Bearer owner")
		request.Header.Set("Content-Type", "application/json")
		request.Header.Set("Idempotency-Key", "admission-refusal")
		return server.Client().Do(request)
	}
	type reply struct {
		status int
		retry  string
		body   string
		err    error
	}
	replies := make(chan reply, 20)
	for range 20 {
		go func() {
			response, err := post()
			if err != nil {
				replies <- reply{err: err}
				return
			}
			body, err := io.ReadAll(response.Body)
			response.Body.Close()
			replies <- reply{response.StatusCode, response.Header.Get("Retry-After"), string(body), err}
		}()
	}
	for _, path := range []string{"/health", "/v1/owner/status"} {
		request := httptest.NewRequest("GET", path, nil)
		request.Header.Set("Authorization", "Bearer owner")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		if response.Code != http.StatusOK {
			t.Fatal("storage admission blocked an independent response", response.Code, response.Body)
		}
	}
	for range 20 {
		select {
		case result := <-replies:
			if result.err != nil || result.status != http.StatusServiceUnavailable || result.retry != "1" ||
				!strings.Contains(result.body, "retry the same request") {
				t.Fatal("lost worker-independent admission refusal", result)
			}
		case <-time.After(15 * time.Second):
			t.Fatal("admission refusal did not complete")
		}
	}
	// Release the actual native gate; the same process/key must recover without prior effects.
	unblock()
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		_, err := tx.Receipt("intake", "admission-refusal")
		if err != storage.ErrNotFound {
			return fmt.Errorf("refusal wrote an immutable receipt: %v", err)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	var accepted []byte
	for range 2 {
		response, err := post()
		if err != nil {
			t.Fatal(err)
		}
		body, err := io.ReadAll(response.Body)
		response.Body.Close()
		if err != nil || response.StatusCode != http.StatusCreated {
			t.Fatal("same-process recovery failed", response.StatusCode, string(body), err)
		}
		if accepted != nil && !bytes.Equal(accepted, body) {
			t.Fatal("recovered-key replay changed the original response")
		}
		accepted = body
	}
}
