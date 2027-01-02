package application

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestSyntheticStatusReadWorkload(t *testing.T) {
	app, db := writerStore(t, 20, 10)
	now := time.Now().UTC()
	app.Clock = func() time.Time { return now }
	sessions := make([]map[string]any, 300)
	for i := range sessions {
		sessions[i] = map[string]any{
			"id": fmt.Sprintf("synthetic-session-%03d", i), "name": fmt.Sprintf("Synthetic writer %03d", i),
			"runtime": "synthetic-runtime", "availability": "present", "first_seen": timestamp(now),
		}

	}
	inventory, err := json.Marshal(sessions)
	if err != nil {
		t.Fatal(err)
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	for i := range 38 {
		id := fmt.Sprintf("synthetic-captain-%03d", i)
		if _, err := tx.Exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at,sessions_json)
			VALUES (?,?,'synthetic-charter','active',?,?,?)`, id, id, timestamp(now), timestamp(now), string(inventory)); err != nil {
			t.Fatal(err)
		}
	}
	if err := tx.Commit(); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<403)
		INSERT INTO work_items SELECT 'synthetic-item-'||i,'fixture','{}','stamp' FROM n;
		WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<418)
		INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at,queue_repository)
		SELECT 'synthetic-execution-'||i,'synthetic-item-'||min(i,403),1,
			CASE WHEN i<=403 THEN json_set(e.state_json,'$.status','running')
			ELSE json_set(e.state_json,'$.status','completed','$.final_output',json('{"reference":"synthetic"}')) END,
			'stamp','stamp','fixture' FROM n,executions e WHERE e.id='execution';
		INSERT INTO attempts SELECT 'synthetic-attempt-'||id,id,'development',?,NULL FROM executions;
		WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<328)
		INSERT INTO writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,ended_at,session_id)
		SELECT 'synthetic-writer-'||i,'execution','up','captain','synthetic-runtime','synthetic-nonce-'||i,
			'synthetic-digest-'||i,'stopped',?,?,'synthetic-session-'||i FROM n;
		WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<3128)
		INSERT INTO request_receipts SELECT 'synthetic','key-'||i,'digest','{}' FROM n;`,
		timestamp(now.Add(-2*time.Hour)), timestamp(now), timestamp(now)); err != nil {
		t.Fatal(err)
	}
	before, err := app.Inspect(context.Background(), "up")
	if err != nil {
		t.Fatal(err)
	}
	for _, read := range []struct {
		name string
		run  func() error
	}{
		{"availability", func() error {
			return app.Store.Read(context.Background(), func(tx storage.Tx) error { _, err := sessionReportsSnapshot(tx); return err })
		}},
		{"pickup", func() error {
			return app.Store.Read(context.Background(), func(tx storage.Tx) error { _, err := pickupSnapshot(tx, now); return err })
		}},
		{"sessions", func() error {
			return app.Store.Read(context.Background(), func(tx storage.Tx) error {
				current, err := pickupSnapshot(tx, now)
				if err != nil {
					return err
				}
				_, err = sessionFlags(tx, nil, now, current, false)
				return err
			})
		}},
		{"overdue", func() error {
			return app.Store.Read(context.Background(), func(tx storage.Tx) error { _, err := activeOverdueFlags(tx, now, nil, nil, ""); return err })
		}},
		{"captains", func() error { _, err := app.Captains(context.Background(), 100); return err }},
		{"flags", func() error { _, err := app.Flags(context.Background()); return err }},
	} {
		start := time.Now()
		if err := read.run(); err != nil {
			t.Fatal(read.name, err)
		}
		t.Logf("%s: %s", read.name, time.Since(start))
	}

	started, release := make(chan struct{}, 4), make(chan struct{})
	app.Clock = func() time.Time {
		started <- struct{}{}
		<-release
		return now
	}
	done := make(chan error, 4)
	validate := func(raw any, err error, field string, count int) error {
		if err != nil {
			return err
		}
		raw, _, err = contract.Decode(responseJSON(t, raw))
		if err != nil {
			return err
		}
		body, ok := contract.ObjectValues(raw)
		if !ok {
			return fmt.Errorf("%s response is not an object", field)
		}
		rows, ok := body[field].([]any)
		if !ok || len(rows) != count {
			return fmt.Errorf("%s projection changed: got %d rows, want %d", field, len(rows), count)
		}
		return nil
	}
	for range 2 {
		go func() {
			raw, err := app.Flags(context.Background())
			done <- validate(raw, err, "flags", 400)
		}()
		go func() {
			raw, err := app.Captains(context.Background(), 100)
			done <- validate(raw, err, "captains", 39)
		}()
	}
	for range 4 {
		<-started
	}
	writeDone := make(chan error, 1)
	start := time.Now()
	go func() {
		_, err := app.SetDispatch(context.Background(), contract.DispatchUpdate{MaxWriters: pointer(int64(21))})
		writeDone <- err
	}()
	close(release)
	for range 4 {
		if err := <-done; err != nil {
			t.Error("concurrent status read", err)
		}
	}
	if err := <-writeDone; err != nil {
		t.Error("dispatch write blocked by own status reads", err)
	}
	t.Logf("four status reads and dispatch write: %s", time.Since(start))
	app.Clock = func() time.Time { return now }
	after, err := app.Inspect(context.Background(), "up")
	if err != nil || !bytes.Equal(responseJSON(t, before), responseJSON(t, after)) {
		t.Fatal("status reads changed execution state/version", err)
	}
	var limit, items, executions, writers, receipts, attempts int
	if err := db.QueryRow(`SELECT max_writers,(SELECT count(*) FROM work_items),
		(SELECT count(*) FROM executions),(SELECT count(*) FROM writers),
		(SELECT count(*) FROM request_receipts),(SELECT count(*) FROM attempts)
		FROM dispatch_settings`).Scan(&limit, &items, &executions, &writers, &receipts, &attempts); err != nil {
		t.Fatal(err)
	}
	if limit != 21 || items != 405 || executions != 419 || writers != 328 || receipts != 3128 || attempts != 419 {
		t.Fatal("dispatch write or status reads changed fixture lifecycle counts", limit, items, executions, writers, receipts, attempts)
	}
}

func TestCaptainProjectionKeepsSnapshotAndLatestAvailabilityIdentity(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC()
	stamp := timestamp(now)
	const identity = "00000000-0000-0000-0000-000000000001"
	const reference = "ghapp://sessions/" + identity
	if _, err := db.Exec(`UPDATE captains SET session_ref=?,created_at=?,heartbeat_at=? WHERE id='captain'`,
		reference, stamp, stamp); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at,sessions_json)
		VALUES ('z-first',?,'charter','ended',?,?,?),
		       ('a-last',?,'charter','ended',?,?,?)`,
		reference, stamp, stamp, `[{"id":"`+identity+`","runtime":"copilot-app","availability":"present"}]`,
		reference, stamp, stamp, `[{"id":"`+identity+`","availability":"deleted"},
			{"id":"`+identity+`","runtime":"other-runtime","availability":"present"},
			{"id":"`+identity+`","availability":"unverified"}]`); err != nil {
		t.Fatal(err)
	}
	var snapshot captainProjection
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		rows, err := tx.Captains(100, true)
		if err != nil {
			return err
		}
		snapshot, err = captainViewSnapshot(tx, rows, true, sessionReportsSnapshot)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`UPDATE captains SET sessions_json='[]'; UPDATE captains SET state='ended' WHERE id='captain'`); err != nil {
		t.Fatal(err)
	}
	views, err := snapshot.views(now)
	if err != nil {
		t.Fatal(err)
	}
	for _, view := range views {
		if view.ID == "captain" {
			if !view.Live || view.SessionAvailability != "deleted" || view.SessionLink.URL != nil {
				t.Fatal("snapshot, heartbeat/rowid precedence, or runtime fallback changed", view)
			}
			return
		}
	}
	t.Fatal("snapshot omitted the target Captain")
}

func TestCaptainSummaryListCutsRepeatedTransfer(t *testing.T) {
	app, db := writerStore(t, 20, 10)
	now := time.Now().UTC()
	app.Clock = func() time.Time { return now }
	sessions := make([]map[string]any, 300)
	for i := range sessions {
		sessions[i] = map[string]any{
			"id": fmt.Sprintf("synthetic-session-%03d", i), "name": fmt.Sprintf("Synthetic writer %03d", i),
			"runtime": "synthetic-runtime", "availability": "present", "first_seen": timestamp(now),
		}
	}
	inventory, err := json.Marshal(sessions)
	if err != nil {
		t.Fatal(err)
	}
	for i := range 100 {
		id := fmt.Sprintf("synthetic-captain-%03d", i)
		if _, err := db.Exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at,sessions_json)
			VALUES (?,?,'synthetic-charter','active',?,?,?)`, id, id, timestamp(now), timestamp(now), string(inventory)); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := db.Exec(`WITH RECURSIVE n(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM n WHERE i<2999)
		INSERT INTO writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,ended_at,session_id,end_reason)
		SELECT 'synthetic-writer-'||i,'execution','up',printf('synthetic-captain-%03d',i/30),'synthetic-runtime',
			'synthetic-nonce-'||i,'synthetic-digest-'||i,'stopped',?,?,'synthetic-ended-'||i,'synthetic end' FROM n`,
		timestamp(now.Add(-2*time.Hour)), timestamp(now)); err != nil {
		t.Fatal(err)
	}
	read := func(limit int, summary bool, condition ConditionalRead) (OperatorResponse, []byte, time.Duration) {
		start := time.Now()
		response, err := app.CaptainList(context.Background(), limit, summary, condition)
		elapsed := time.Since(start)
		if err != nil {
			t.Fatal(err)
		}
		if response.NotModified {
			return response, nil, elapsed
		}
		return response, response.Body.(EncodedResponse).JSON, elapsed
	}
	rows := func(body []byte) []map[string]any {
		var page struct {
			Captains []map[string]any `json:"captains"`
		}
		if err := json.Unmarshal(body, &page); err != nil {
			t.Fatal(err)
		}
		return page.Captains
	}
	omitted := []string{"pickup", "sessions", "ended_writers", "usage_backfill"}
	for _, tt := range []struct {
		client string
		limit  int
	}{{"shift status", 100}, {"Scribe dashboard", 25}} {
		_, full, fullTime := read(tt.limit, false, ConditionalRead{})
		tagged, summary, summaryTime := read(tt.limit, true, ConditionalRead{})
		t.Logf("%s limit=%d: full %d bytes in %s; summary %d bytes in %s (%.1f%% of full)",
			tt.client, tt.limit, len(full), fullTime, len(summary), summaryTime, 100*float64(len(summary))/float64(len(full)))
		if len(summary)*5 > len(full) {
			t.Fatalf("%s summary is %d of %d bytes; want at least 80%% less", tt.client, len(summary), len(full))
		}
		fullRows, summaryRows := rows(full), rows(summary)
		if len(fullRows) != tt.limit || len(summaryRows) != tt.limit {
			t.Fatalf("%s rows: full %d summary %d", tt.client, len(fullRows), len(summaryRows))
		}
		for i, row := range fullRows {
			if row["id"] != "captain" && len(row["ended_writers"].([]any)) != 30 {
				t.Fatalf("full view lost ended writers: %v", row["ended_writers"])
			}
			for _, key := range omitted {
				if _, ok := summaryRows[i][key]; ok {
					t.Fatalf("summary kept heavy field %s", key)
				}
				delete(row, key)
			}
			for _, key := range []string{"open_intents", "successors", "cleanup_pending", "session_link", "live", "stale_at"} {
				if _, ok := summaryRows[i][key]; !ok {
					t.Fatalf("summary dropped %s", key)
				}
			}
			if !reflect.DeepEqual(row, summaryRows[i]) {
				t.Fatalf("summary diverged from full view:\n%v\n%v", summaryRows[i], row)
			}
		}
		for _, match := range []string{tagged.ETag, strings.TrimPrefix(tagged.ETag, "W/"), `"other", ` + tagged.ETag} {
			if unchanged, body, _ := read(tt.limit, true, ConditionalRead{IfNoneMatch: match}); !unchanged.NotModified || body != nil || unchanged.ETag != tagged.ETag {
				t.Fatalf("%s If-None-Match %q was not 304", tt.client, match)
			}
		}
		if changed, _, _ := read(tt.limit, true, ConditionalRead{IfNoneMatch: `"other"`}); changed.NotModified {
			t.Fatal("unmatched tag returned 304")
		}
	}
	// The list projection before summaries: full rows and every inventory decoded per read.
	previous := func(limit int) time.Duration {
		start := time.Now()
		if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
			rows, err := tx.Captains(limit, true)
			if err != nil {
				return err
			}
			snapshot, err := captainViewSnapshot(tx, rows, true, sessionReportsSnapshot)
			if err != nil {
				return err
			}
			views, err := snapshot.views(now)
			if err != nil {
				return err
			}
			_, err = encodeResponse(map[string]any{"captains": views})
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return time.Since(start)
	}
	median := func(measure func() time.Duration) time.Duration {
		samples := make([]time.Duration, 7)
		for i := range samples {
			samples[i] = measure()
		}
		slices.Sort(samples)
		return samples[len(samples)/2]
	}
	store := &countingStore{Store: app.Store}
	app.Store = store
	for _, limit := range []int{100, 25} {
		before := median(func() time.Duration { return previous(limit) })
		store.fetched = 0
		summary := median(func() time.Duration { _, _, elapsed := read(limit, true, ConditionalRead{}); return elapsed })
		t.Logf("limit=%d warm median projection: previous full %s, summary %s (%.1f%% of previous)",
			limit, before, summary, 100*float64(summary)/float64(before))
		if store.fetched != 0 {
			t.Fatalf("warm summary reads fetched %d unchanged inventories", store.fetched)
		}
	}
	reported := recordedSessionKey("synthetic-session-007", "synthetic-runtime")
	sessions[7]["availability"] = "missing"
	heartbeat := contract.CaptainHeartbeat{CharterRevision: "synthetic-charter", WakeCount: "1", State: "active"}
	for _, session := range sessions {
		raw, err := json.Marshal(session)
		if err != nil {
			t.Fatal(err)
		}
		var native contract.NativeSession
		if err := json.Unmarshal(raw, &native); err != nil {
			t.Fatal(err)
		}
		heartbeat.Sessions = append(heartbeat.Sessions, native)
	}
	if _, err := app.CaptainHeartbeat(context.Background(), "synthetic-captain-099", heartbeat); err != nil {
		t.Fatal(err)
	}
	read(25, true, ConditionalRead{})
	if store.fetched != 1 {
		t.Fatalf("read after one heartbeat fetched %d inventories, want 1", store.fetched)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		cached, err := app.inventories.reports(tx, app.inventories.snapshot())
		if err != nil {
			return err
		}
		scanned, err := sessionReportsSnapshot(tx)
		if err != nil {
			return err
		}
		if cached[reported] != "missing" || !reflect.DeepEqual(cached, scanned) {
			t.Fatalf("cached reports %s diverged from a full scan %s", cached[reported], scanned[reported])
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	// A read that observed write state before a heartbeat but started after it committed,
	// with an unchanged store version (a same-microsecond heartbeat), must not reuse its entry.
	cachedReports := func(before map[string]inventoryWrites) map[sessionKey]string {
		var cached map[sessionKey]string
		if err := app.Store.Read(context.Background(), func(tx storage.Tx) (err error) {
			cached, err = app.inventories.reports(tx, before)
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return cached
	}
	cachedReports(app.inventories.snapshot())
	queued := app.inventories.snapshot()
	end := app.inventories.begin("synthetic-captain-099")
	if _, err := db.Exec(`UPDATE captains SET sessions_json=(SELECT json_group_array(CASE
		WHEN json_extract(value,'$.id')='synthetic-session-007' THEN json_set(value,'$.availability','deleted')
		ELSE json(value) END) FROM json_each(captains.sessions_json))
		WHERE id='synthetic-captain-099'`); err != nil {
		t.Fatal(err)
	}
	end()
	store.fetched = 0
	if got := cachedReports(queued)[reported]; got != "deleted" || store.fetched != 1 {
		t.Fatalf("queued read reported %q after %d fetches; want the committed deleted report", got, store.fetched)
	}
	// Reports read while a write is in flight are used but never cached.
	end = app.inventories.begin("synthetic-captain-099")
	cachedReports(app.inventories.snapshot())
	end()
	store.fetched = 0
	cachedReports(app.inventories.snapshot())
	cachedReports(app.inventories.snapshot())
	if store.fetched != 1 {
		t.Fatalf("reads after an in-flight write fetched %d inventories, want 1", store.fetched)
	}
	tagged, _, _ := read(25, true, ConditionalRead{})
	app.Clock = func() time.Time { return now.Add(24 * time.Hour) }
	stale, body, _ := read(25, true, ConditionalRead{IfNoneMatch: tagged.ETag})
	if stale.NotModified || stale.ETag == tagged.ETag || rows(body)[0]["live"] != false {
		t.Fatal("time-only liveness change kept the old list tag")
	}
}

// countingStore counts inventory bodies fetched by reads.
type countingStore struct {
	storage.Store
	fetched int
}

func (s *countingStore) Read(ctx context.Context, read func(storage.Tx) error) error {
	return s.Store.Read(ctx, func(tx storage.Tx) error { return read(countingTx{tx, s}) })
}

type countingTx struct {
	storage.Tx
	store *countingStore
}

func (tx countingTx) CaptainInventoriesByID(ids []string) (map[string]string, error) {
	tx.store.fetched += len(ids)
	return tx.Tx.CaptainInventoriesByID(ids)
}
