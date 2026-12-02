package application

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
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
			return app.Store.Read(context.Background(), func(tx storage.Tx) error { _, err := activeOverdueFlags(tx, now, nil, ""); return err })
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
		_, err := app.SetDispatch(context.Background(), contract.DispatchUpdate{MaxWriters: pointer(json.Number("21"))})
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
		rows, err := tx.Captains(100)
		if err != nil {
			return err
		}
		snapshot, err = captainViewSnapshot(tx, rows)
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
