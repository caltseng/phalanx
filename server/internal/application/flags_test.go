package application

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestFlagDerivationsRespectPerFamilyBoundWithoutLifecycleEffects(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC()
	app.Clock = func() time.Time { return now }
	stale := timestamp(now.Add(-16 * time.Minute))
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	for index := range 210 {
		id := fmt.Sprintf("stale-%03d", index)
		if _, err := tx.Exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at)
			VALUES (?,?,'synthetic-charter','active',?,?)`, id, id, stale, stale); err != nil {
			t.Fatal(err)
		}
	}
	if err := tx.Commit(); err != nil {
		t.Fatal(err)
	}
	before, err := app.Inspect(context.Background(), "up")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := app.Flags(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var result struct {
		Flags []FlagView `json:"flags"`
	}
	if err := json.Unmarshal(responseJSON(t, raw), &result); err != nil {
		t.Fatal(err)
	}
	staleCount := 0
	for _, flag := range result.Flags {
		if flag.Kind == "captain_stale" {
			staleCount++
		}
	}
	if staleCount != 200 {
		t.Fatal("bounded stale-Captain projection changed", staleCount)
	}
	after, err := app.Inspect(context.Background(), "up")
	if err != nil || string(responseJSON(t, after)) != string(responseJSON(t, before)) {
		t.Fatal("deriving flags changed work state/history/capacity", err)
	}
}

func TestScopedWriterFlagsDoNotLeakUnrelatedStoredFlags(t *testing.T) {
	app, db := writerStore(t, 1, 1)
	ctx := context.Background()
	registered, err := app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{
		ExpectedVersion: "1", CaptainID: "captain", Runtime: "synthetic-runtime",
		Nonce: "synthetic-flags-0001", TokenDigest: contract.Digest("flag-token")})
	if err != nil {
		t.Fatal(err)
	}
	execution, writerID, attempt := decodeBinding(t, registered)
	for _, request := range []contract.Flag{
		{FlagKey: contract.FlagKey{Kind: "scoped", ItemID: "up", ExecutionID: "execution"}, Reason: "Owned", Recovery: "Owned action"},
		{FlagKey: contract.FlagKey{Kind: "unrelated", ItemID: "down", ExecutionID: "another"}, Reason: "Other", Recovery: "Other action"},
		{FlagKey: contract.FlagKey{Kind: "global"}, Reason: "Global", Recovery: "Global action"},
	} {
		if _, err := app.RaiseFlag(ctx, request); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := app.CurrentWriter(ctx, writerID)
	if err != nil {
		t.Fatal(err)
	}
	var response struct {
		Flags []FlagView `json:"flags"`
	}
	if err := json.Unmarshal(responseJSON(t, raw), &response); err != nil {
		t.Fatal(err)
	}
	if len(response.Flags) != 1 || response.Flags[0].Kind != "scoped" {
		t.Fatal("current writer received flags from another execution or global scope", string(responseJSON(t, raw)))
	}
	var version int64
	var ended *string
	if err := db.QueryRow("SELECT version FROM executions WHERE id='execution'").Scan(&version); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT ended_at FROM attempts WHERE id=?", *attempt).Scan(&ended); err != nil {
		t.Fatal(err)
	}
	if version != execution.Version || ended != nil {
		t.Fatal("flag writes/reads changed lifecycle or active ownership", version, ended)
	}
}

func TestPickupKeepsEmptyPersistedDependencyWaitAsBlocker(t *testing.T) {
	state, err := contract.Canonical(Start(MergedTarget, ReadyMode))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	ready, empty := now.UnixMilli()-1, "[]"
	row := storage.QueueProjection{ID: "execution", ItemID: "item", RepositoryID: "fixture", Stage: "development",
		StateJSON: state, ReadySince: &ready, DependencyWait: &empty}
	current := pickupContext{admissionContext: admissionContext{Capacity: storage.DispatchSettings{MaxWriters: 2, MaxBuildingWriters: 1}},
		Captains:  []pickupCaptain{{ID: "captain", Repositories: map[string]*string{"fixture": nil}}},
		Admission: map[Stage]*string{Development: nil}, Holds: map[string]string{}}
	decision, err := pickupDecision(row, now, current)
	if err != nil || decision.Eligible || decision.Code != "dependency" ||
		decision.Reason == nil || *decision.Reason != "Persisted dependency wait requires reconciliation" {
		t.Fatal("empty non-null dependency marker became permission to dispatch", decision, err)
	}
	wait := `[{"upstream_id":"first","reason":"needs merge"},{"upstream_id":"second","reason":"needs report"}]`
	row.DependencyWait = &wait
	decision, err = pickupDecision(row, now, current)
	if err != nil || decision.Reason == nil || *decision.Reason != "Waiting on dependency first: needs merge; second: needs report" {
		t.Fatal("typed dependency wait changed the ordered explanation", decision, err)
	}
	for _, invalid := range []string{`null`, `{}`, `[null]`, `[{"upstream_id":"first","reason":7}]`} {
		row.DependencyWait = &invalid
		if _, err := pickupDecision(row, now, current); err == nil {
			t.Fatal("malformed persisted wait allowed pickup", invalid)
		}
	}
	row.DependencyWait = nil
	decision, err = pickupDecision(row, now, current)
	if err != nil || !decision.Eligible || len(decision.CaptainIDs) != 1 || decision.CaptainIDs[0] != "captain" {
		t.Fatal("cleared dependency marker did not restore scoped pickup", decision, err)
	}

}

func TestTypedCaptainScopeRejectsInvalidReadiness(t *testing.T) {
	scope, err := captainScope(storage.Captain{PickupJSON: `{"repositories":{"ready":null,"blocked":"checkout missing"}}`})
	if err != nil || len(scope) != 2 || scope["ready"] != nil || textValue(scope["blocked"]) != "checkout missing" {
		t.Fatal("typed pickup lost repository readiness", scope, err)
	}
	for _, raw := range []string{`null`, `{}`, `{"repositories":null}`, `{"repositories":{"repo":true}}`} {
		if _, err := captainScope(storage.Captain{PickupJSON: raw}); err == nil {
			t.Fatal("invalid stored readiness was accepted", raw)
		}
	}
}

func TestSessionFlagsMergeTypedReportsWithEarliestFirstSeen(t *testing.T) {
	app, _ := writerStore(t, 2, 1)
	now := time.Now().UTC()
	first := timestamp(now.Add(-time.Hour))
	later := timestamp(now.Add(-time.Minute))
	current := pickupContext{
		AllCaptains: []storage.Captain{
			{ID: "older", SessionsJSON: `[{"id":"orphan","name":"old name","first_seen":"` + first + `","writer_nonce":"nonce","availability":"present"}]`},
			{ID: "newer", SessionsJSON: `[{"id":"orphan","name":"new name","first_seen":"` + later + `"}]`},
		},
		Live: map[string]storage.Captain{"older": {}, "newer": {}},
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		registered := "registered"
		flags, err := sessionFlags(tx, []storage.FlagWriter{{Nonce: "nonce", ItemID: "item", ExecutionID: "execution", SessionID: &registered}},
			now, current, true)
		if err != nil {
			return err
		}
		if len(flags) != 1 || flags[0].Kind != "duplicate_writer" || flags[0].FirstSeen != first ||
			flags[0].CaptainID != "newer" || flags[0].Reason != "Session orphan (new name) carries item item, whose writer is registered" {
			t.Fatal("session merge lost earliest time, latest name/owner or inherited nonce", flags)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}
