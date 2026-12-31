package application

import (
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestQuarantineIntakePinsMainAndDoesNotEnterReadyQueue(t *testing.T) {
	app, db := writerStore(t, 1, 1)
	result, err := app.Intake(t.Context(), contract.Intake{
		RepositoryID: "fixture", Goal: "Re-enable a quarantined test", Target: "checked_in",
		PublicationMode: "ready", Priority: "normal", Actor: "owner",
		QuarantineMonitor: &contract.QuarantineMonitor{
			Fix: strings.Repeat("a", 40), Required: 20, MergedAt: time.Now().UTC().Format(time.RFC3339Nano),
			Tests: []contract.QuarantineTest{{Test: "suite.Test.exact", Runner: "windows-latest"}},
		},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	item := result.(map[string]any)
	var status string
	if err := db.QueryRow(`SELECT json_extract(state_json, '$.status')
		FROM executions WHERE item_id = ?`, item["id"]).Scan(&status); err != nil {
		t.Fatal(err)
	}
	if item["target_branch"] != "main" || status != string(WaitingForExternal) {
		t.Fatalf("intake branch=%v, status=%q", item["target_branch"], status)
	}
	if err := app.Store.Read(t.Context(), func(tx storage.Tx) error {
		if _, err := tx.QueuedExecution(item["id"].(string)); err != storage.ErrNotFound {
			t.Fatalf("passive intake should not have a queued execution: %v", err)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestQuarantineSoakWaitsWithoutWriterAndQueuesAfterThreshold(t *testing.T) {
	app, db := writerStore(t, 1, 1)
	now := time.Now().UTC()
	pair := contract.QuarantineTest{Test: "suite.Test.exact", Runner: "windows-latest"}
	monitor := contract.QuarantineMonitor{Fix: strings.Repeat("a", 40), Required: 2, Tests: []contract.QuarantineTest{pair},
		MergedAt: now.Add(-24 * time.Hour).Format(time.RFC3339Nano)}
	state := startSoak(Start(MergedTarget, ReadyMode), monitor, now)
	text, err := contract.Canonical(state)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec("UPDATE executions SET state_json = ? WHERE id = 'execution'", text); err != nil {
		t.Fatal(err)
	}
	if _, err := app.RegisterWriter(t.Context(), "up", "execution", contract.WriterRegistration{
		ExpectedVersion: "1", CaptainID: "captain", Runtime: "synthetic-runtime",
		Nonce: "soak-writer-0001", TokenDigest: contract.Digest("soak-token")}); err == nil {
		t.Fatal("passive soak accepted a writer")
	}
	if err := app.Store.Read(t.Context(), func(tx storage.Tx) error {
		for _, tc := range []struct {
			at   time.Time
			want int
		}{{now.Add(-time.Second), 0}, {now, 1}} {
			flags, err := quarantineFlags(tx, tc.at, "execution")
			if err != nil {
				return err
			}
			if len(flags) != tc.want {
				t.Fatalf("deadline at %s: got %v, want %d flags", tc.at, flags, tc.want)
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	observation := contract.SoakObservation{ExpectedVersion: "1", RunID: 101, RunNumber: 10, Attempt: 1,
		Results: []contract.SoakResult{{QuarantineTest: pair, Replica: 1, Outcome: "pass"}}}
	if _, err := app.RecordSoak(t.Context(), "up", "execution", observation); err != nil {
		t.Fatal(err)
	}
	observation.ExpectedVersion = "2"
	if _, err := app.RecordSoak(t.Context(), "up", "execution", observation); err != nil {
		t.Fatal(err)
	}
	got, version := externalState(t, db)
	if got.Status != WaitingForExternal || got.Soak.Streaks[0] != 1 || version != 2 {
		t.Fatalf("replay changed the monitor: %+v, version %d", got.Soak, version)
	}
	observation.RunID, observation.RunNumber = 102, 11
	if _, err := app.RecordSoak(t.Context(), "up", "execution", observation); err != nil {
		t.Fatal(err)
	}
	got, version = externalState(t, db)
	if got.Status != Queued || got.Soak.Action != "reenable" || got.Soak.Streaks[0] != 2 || version != 3 {
		t.Fatalf("threshold did not dispatch re-enablement: %+v, version %d", got.Soak, version)
	}
	var writers, attempts int
	if err := db.QueryRow(`SELECT (SELECT count(*) FROM writers), (SELECT count(*) FROM attempts)`).Scan(&writers, &attempts); err != nil {
		t.Fatal(err)
	}
	if writers != 0 || attempts != 0 {
		t.Fatalf("soak consumed capacity: %d writers, %d attempts", writers, attempts)
	}
}

func TestQuarantineFailureResetsOnlyItsExactPair(t *testing.T) {
	now := time.Now().UTC()
	windows := contract.QuarantineTest{Test: "suite.Test.exact", Runner: "windows-latest"}
	linux := contract.QuarantineTest{Test: windows.Test, Runner: "ubuntu-latest"}
	monitor := contract.QuarantineMonitor{Required: 2, Tests: []contract.QuarantineTest{windows, linux}}
	state := startSoak(Start(MergedTarget, ReadyMode), monitor, now)
	state.Soak.Streaks = []int64{1, 1}
	observation := contract.SoakObservation{RunID: 3, RunNumber: 3, Attempt: 2,
		Results: []contract.SoakResult{{QuarantineTest: windows, Replica: 1, Outcome: "pass"},
			{QuarantineTest: windows, Replica: 2, Outcome: "fail"},
			{QuarantineTest: linux, Replica: 1, Outcome: "pass"}}}
	rerun, err := observeSoak(state, observation, now)
	if err != nil || rerun.Soak != state.Soak {
		t.Fatal("rerun was counted", err)
	}
	observation.Attempt = 1
	next, err := observeSoak(state, observation, now)
	if err != nil || next.Status != Queued || next.Soak.Action != "investigate" ||
		next.Soak.Streaks[0] != 0 || next.Soak.Streaks[1] != 2 || state.Soak.Streaks[0] != 1 {
		t.Fatalf("wrong failure attribution: %+v, %v", next.Soak, err)
	}
}
