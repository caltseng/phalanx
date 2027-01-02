package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestReconcilerExpiryOnColdAppDoesNotReleaseWriter(t *testing.T) {
	first, db := writerStore(t, 2, 1)
	ctx := context.Background()
	start := time.Now().UTC().Truncate(time.Microsecond)
	first.Clock = func() time.Time { return start }
	registration := contract.WriterRegistration{
		ExpectedVersion: "1", CaptainID: "captain", Runtime: "synthetic-runtime",
		Nonce: "synthetic-reconciler-0001", TokenDigest: contract.Digest("first-writer"),
	}
	raw, err := first.RegisterWriter(ctx, "up", "execution", registration)
	if err != nil {
		t.Fatal(err)
	}
	execution, writerID, _ := decodeBinding(t, raw)
	if _, err := first.ReconcilerHeartbeat(ctx, "reconciler", nil); err != nil {
		t.Fatal(err)
	}

	cold := New(first.Store)
	boundary := start.Add(15 * time.Minute)
	now := boundary.Add(-time.Microsecond)
	cold.Clock = func() time.Time { return now }
	staleFlags := func() []FlagView {
		t.Helper()
		var stale []FlagView
		if err := cold.Store.Read(ctx, func(tx storage.Tx) error {
			var err error
			stale, err = reconcilerStaleFlags(tx, cold.Clock())
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return stale
	}
	if stale := staleFlags(); len(stale) != 0 {
		t.Fatalf("reconciler flagged before expiry: %+v", stale)
	}
	now = boundary
	if stale := staleFlags(); len(stale) != 1 || stale[0].FirstSeen != timestamp(boundary) {
		t.Fatalf("reconciler not flagged at expiry: %+v", stale)
	}
	if _, err := db.Exec("UPDATE captains SET heartbeat_at=? WHERE id='captain'", timestamp(now)); err != nil {
		t.Fatal(err)
	}
	registration.ExpectedVersion = json.Number(fmt.Sprint(execution.Version))
	registration.Nonce = "synthetic-reconciler-0002"
	registration.TokenDigest = contract.Digest("replacement-writer")
	registration.Replaces = &writerID
	_, err = cold.RegisterWriter(ctx, "up", "execution", registration)
	var conflict *Conflict
	if !errors.As(err, &conflict) || !strings.Contains(err.Error(), "session is stopped") {
		t.Fatalf("expected the stopped-session fence, got %v", err)
	}
	if err := cold.Store.Read(ctx, func(tx storage.Tx) error {
		writer, err := tx.OpenWriterRecord("execution")
		if err != nil {
			return err
		}
		if writer == nil || writer.ID != writerID || !writer.Building {
			return fmt.Errorf("original writer lost its Building allocation")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := cold.ReconcilerHeartbeat(ctx, "reconciler", nil); err != nil {
		t.Fatal(err)
	}
	if stale := staleFlags(); len(stale) != 0 {
		t.Fatalf("heartbeat did not clear staleness: %+v", stale)
	}
}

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

func TestFlagsNameTheirWorkWithoutChangingFlagRecords(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	ctx := context.Background()
	const url = "https://github.com/example/service/pull/7"
	if _, err := db.Exec("UPDATE executions SET state_json=json_set(state_json,'$.primary_pr',?) WHERE id='execution'", url); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec("UPDATE work_items SET request_json=json_set(request_json,'$.goal','Add export') WHERE id='up'"); err != nil {
		t.Fatal(err)
	}
	for _, key := range []contract.FlagKey{{Kind: "synthetic", ItemID: "up", ExecutionID: "execution"}, {Kind: "synthetic"}} {
		if _, err := app.RaiseFlag(ctx, contract.Flag{FlagKey: key, Reason: "reason", Recovery: "recovery"}); err != nil {
			t.Fatal(err)
		}
	}
	raw, err := app.Flags(ctx)
	if err != nil {
		t.Fatal(err)
	}
	subjects := raw.(map[string]any)["subjects"].(map[string]flagSubject)
	subject := subjects["execution"]
	var repository string
	if err := db.QueryRow("SELECT repository_id FROM work_items WHERE id='up'").Scan(&repository); err != nil {
		t.Fatal(err)
	}
	if len(subjects) != 1 || subject.Title != "Add export" || subject.RepositoryID != repository ||
		subject.PRURL == nil || *subject.PRURL != url {
		t.Fatalf("flag subjects = %+v", subjects)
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

func TestScopedPausePicksOnlyUnpausedCaptains(t *testing.T) {
	state, err := contract.Canonical(Start(MergedTarget, ReadyMode))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	ready := now.UnixMilli() - 1
	row := storage.QueueProjection{ID: "execution", ItemID: "item", RepositoryID: "fixture", Stage: "development",
		StateJSON: state, ReadySince: &ready}
	repositories := map[string]*string{"fixture": nil}
	current := pickupContext{admissionContext: admissionContext{Capacity: storage.DispatchSettings{MaxWriters: 2, MaxBuildingWriters: 1}},
		Captains: []pickupCaptain{
			{ID: "codex-captain", Repositories: repositories, Runtime: "codex", Account: "funded"},
			{ID: "app-captain", Repositories: repositories, Runtime: "copilot-app", Account: "team"},
		},
		Admission: map[Stage]*string{Development: nil}, Holds: map[string]string{}}
	pick := func(pauses ...storage.DispatchPause) PickupDecision {
		t.Helper()
		current.Capacity.PausedScopes = pauses
		decision, err := pickupDecision(row, now, current)
		if err != nil {
			t.Fatal(err)
		}
		return decision
	}
	only := func(decision PickupDecision, id string) bool {
		return decision.Eligible && len(decision.CaptainIDs) == 1 && decision.CaptainIDs[0] == id
	}
	if decision := pick(); !decision.Eligible || len(decision.CaptainIDs) != 2 {
		t.Fatal("unpaused Captains lost pickup", decision)
	}
	if decision := pick(storage.DispatchPause{Runtime: "codex", Reason: "quota"}); !only(decision, "app-captain") {
		t.Fatal("codex pause did not leave the app Captain eligible", decision)
	}
	if decision := pick(storage.DispatchPause{Runtime: "copilot-app", Reason: "quota"}); !only(decision, "codex-captain") {
		t.Fatal("app pause did not leave the codex Captain eligible", decision)
	}
	if decision := pick(storage.DispatchPause{Runtime: "codex", Account: "other", Reason: "quota"}); len(decision.CaptainIDs) != 2 {
		t.Fatal("another account's pause blocked a funded account", decision)
	}
	if decision := pick(storage.DispatchPause{Runtime: "codex", Account: "funded", Reason: "quota"}); !only(decision, "app-captain") {
		t.Fatal("account pause did not apply to its account", decision)
	}
	decision := pick(storage.DispatchPause{Runtime: "codex", Reason: "codex quota"},
		storage.DispatchPause{Runtime: "copilot-app", Account: "team", Reason: "app quota"})
	if decision.Eligible || decision.Code != "paused" || decision.Reason == nil ||
		*decision.Reason != "Dispatch is paused for runtime codex: codex quota; Dispatch is paused for runtime copilot-app account team: app quota" {
		t.Fatal("all-paused scope did not explain its pauses", decision)
	}
	current.Capacity.Paused = true
	if decision := pick(); decision.Code != "paused" || *decision.Reason != "Dispatch is paused" {
		t.Fatal("global pause no longer blocks every scope", decision)
	}
}

func TestCaptainHoldPersistsUntilSupersededOrVersionChanges(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	ctx := context.Background()
	now := time.Now().UTC()
	record := func(id, action string, version int64, age time.Duration) {
		t.Helper()
		if err := app.Store.Write(ctx, func(tx storage.Tx) error {
			return tx.InsertCaptainAction(id, "execution", "captain", version, action, "Lane order", timestamp(now.Add(-age)))
		}); err != nil {
			t.Fatal(err)
		}
	}
	held := func(wake time.Time) bool {
		t.Helper()
		if _, err := db.Exec("UPDATE captains SET heartbeat_at=?", timestamp(wake)); err != nil {
			t.Fatal(err)
		}
		var found bool
		if err := app.Store.Read(ctx, func(tx storage.Tx) error {
			current, err := pickupSnapshot(tx, wake)
			_, found = current.Holds["execution"]
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return found
	}
	record("hold", "held", 1, 0)
	for _, wake := range []time.Duration{0, 31 * time.Minute, 6 * time.Hour} {
		if !held(now.Add(wake)) {
			t.Fatal("deliberate hold lapsed on a later wake", wake)
		}
	}
	record("released", "released", 1, -time.Minute)
	if held(now.Add(2 * time.Minute)) {
		t.Fatal("a later action did not supersede the hold")
	}
	record("rehold", "held", 1, -2*time.Minute)
	if !held(now.Add(3 * time.Minute)) {
		t.Fatal("a fresh hold on the current version was ignored")
	}
	if _, err := db.Exec("UPDATE executions SET version=2 WHERE id='execution'"); err != nil {
		t.Fatal(err)
	}
	if held(now.Add(4 * time.Minute)) {
		t.Fatal("hold survived a version change")
	}
}

func TestPickupBlockNamesStaleReadyCaptains(t *testing.T) {
	now := time.Now().UTC()
	ready := now.UnixMilli() - 1
	row := storage.QueueProjection{RepositoryID: "fixture", Stage: "development", ReadySince: &ready}
	lastHeartbeat := timestamp(now.Add(-time.Hour))
	block := "Native session_workspace is not configured on this runner"
	stale := storage.Captain{ID: "stale-ready", State: "active", HeartbeatAt: lastHeartbeat,
		PickupJSON: `{"repositories":{"fixture":null},"runtime":"runtime-a"}`}
	pick := func(t *testing.T, captain storage.Captain, current pickupContext) PickupDecision {
		t.Helper()
		var err error
		current.StaleReady, err = staleReadyPickup([]storage.Captain{captain}, current.Live)
		if err != nil {
			t.Fatal(err)
		}
		decision, err := pickupDecisionForState(row, Start(MergedTarget, ReadyMode), now, current)
		if err != nil {
			t.Fatal(err)
		}
		return decision
	}
	for _, test := range []struct {
		name, code string
		captains   []pickupCaptain
	}{
		{"no live captain", "no_captain", nil},
		{"uninitialized", "uninitialized", []pickupCaptain{{ID: "new", Runtime: "runtime-b"}}},
		{"unmapped", "repository_blocked", []pickupCaptain{{ID: "unmapped", Runtime: "runtime-b", Initialized: true}}},
		{"blocked runner", "repository_blocked", []pickupCaptain{{
			ID: "blocked", Runtime: "runtime-b", Repositories: map[string]*string{"fixture": &block}}}},
	} {
		t.Run(test.name, func(t *testing.T) {
			decision := pick(t, stale, pickupContext{Captains: test.captains})
			if decision.Eligible || decision.Code != test.code || decision.Reason == nil {
				t.Fatal("stale Captain changed pickup eligibility", decision)
			}
			for _, text := range []string{"Captain stale-ready (runtime-a)", lastHeartbeat, "ready but is stale"} {
				if !strings.Contains(*decision.Reason, text) {
					t.Fatalf("reason %q missing %q", *decision.Reason, text)
				}
			}
			if !strings.Contains(decision.Trigger, "Heartbeat Captain stale-ready (runtime-a)") {
				t.Fatal("missing actionable heartbeat trigger", decision.Trigger)
			}
			if test.name == "blocked runner" && !strings.Contains(*decision.Reason, "Captain blocked (runtime-b): "+block) {
				t.Fatal("runner-specific problem was unattributed", *decision.Reason)
			}
			if test.name == "uninitialized" && !strings.Contains(*decision.Reason, "Captain new (runtime-b)") {
				t.Fatal("uninitialized runner was unattributed", *decision.Reason)
			}
		})
	}
	for _, test := range []struct {
		name   string
		mutate func(*storage.Captain, *pickupContext)
	}{
		{"ended", func(c *storage.Captain, _ *pickupContext) { c.State = "ended" }},
		{"removed", func(c *storage.Captain, _ *pickupContext) { c.RegistryRemovalJSON = &block }},
		{"live", func(c *storage.Captain, p *pickupContext) { p.Live = map[string]storage.Captain{c.ID: *c} }},
		{"blocked", func(c *storage.Captain, _ *pickupContext) {
			c.PickupJSON = `{"repositories":{"fixture":"missing checkout"}}`
		}},
		{"other repository", func(c *storage.Captain, _ *pickupContext) {
			c.PickupJSON = `{"repositories":{"other":null}}`
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			captain, current := stale, pickupContext{}
			test.mutate(&captain, &current)
			decision := pick(t, captain, current)
			if decision.Code != "no_captain" || decision.Reason == nil ||
				*decision.Reason != "No live active Captain with pickup authority" {
				t.Fatal("unrelated Captain produced a stale-ready explanation", decision)
			}
		})
	}
	current := pickupContext{Captains: []pickupCaptain{{
		ID: "ready-live", Runtime: "runtime-b", Repositories: map[string]*string{"fixture": nil}}}}
	decision := pick(t, stale, current)
	if !decision.Eligible || len(decision.CaptainIDs) != 1 || decision.CaptainIDs[0] != "ready-live" ||
		decision.Reason != nil || strings.Contains(decision.Trigger, "stale") {
		t.Fatal("stale readiness changed eligible pickup", decision)
	}
}

func TestPickupReadinessReasonsKeepCaptainIdentity(t *testing.T) {
	now := time.Now().UTC()
	ready := now.UnixMilli() - 1
	block := "checkout missing"
	row := storage.QueueProjection{RepositoryID: "fixture", ReadySince: &ready}
	current := pickupContext{Captains: []pickupCaptain{
		{ID: "first", Runtime: "runtime-a", Repositories: map[string]*string{"fixture": &block}},
		{ID: "second", Runtime: "runtime-b", Repositories: map[string]*string{"fixture": &block}},
	}}
	decision, err := pickupDecisionForState(row, Start(MergedTarget, ReadyMode), now, current)
	if err != nil || decision.Code != "repository_blocked" || decision.Reason == nil ||
		*decision.Reason != "Captain first (runtime-a): checkout missing; Captain second (runtime-b): checkout missing" {
		t.Fatal("identical per-runner problems lost their Captain identities", decision, err)
	}
}

func TestCaptainPickupResolvesDispatchScope(t *testing.T) {
	for _, fixture := range []struct {
		captain          storage.Captain
		runtime, account string
	}{
		{storage.Captain{SessionRef: "codex://threads/00000000-0000-0000-0000-000000000001", PickupJSON: `{"repositories":{}}`}, "codex", ""},
		{storage.Captain{SessionRef: "opaque", PickupJSON: `{"repositories":{}}`}, "", ""},
		{storage.Captain{SessionRef: "codex://threads/00000000-0000-0000-0000-000000000001",
			PickupJSON: `{"repositories":{},"runtime":"copilot-app","account":"team"}`}, "copilot-app", "team"},
	} {
		pickup, err := captainPickup(fixture.captain)
		if err != nil || pickup.runtime != fixture.runtime || pickup.account != fixture.account {
			t.Fatal("Captain dispatch scope", pickup.runtime, pickup.account, err, fixture)
		}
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

func TestCaptainScopeDoesNotInheritRegisteredPickupReadiness(t *testing.T) {
	captain := storage.Captain{PickupJSON: `{"repositories":{"registered":null},"charter_repositories":["explicit"]}`}
	scope, err := captainScope(captain)
	_, explicit := scope["explicit"]
	if err != nil || len(scope) != 1 || !explicit {
		t.Fatal("registered pickup changed separately chartered authority", scope, err)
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

func TestPostMergeCheckIsFlaggedOnlyWhenItFailsOrOverrunsItsLimit(t *testing.T) {
	closed := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	row := storage.ObservationProjection{ItemID: "item", ExecutionID: "execution",
		ClosedAt: timestamp(closed), ObservedAt: timestamp(closed)}
	for _, test := range []struct {
		state, kind string
		age         time.Duration
	}{
		{"deployed", "", time.Minute}, {"deployed", "", 48 * time.Hour}, {"disabled", "", time.Minute},
		{"pending", "", deploymentMissingDelay - time.Microsecond},
		{"pending", "deployment_missing", deploymentMissingDelay},
		{"failed", "deployment_failed", time.Minute}, {"failed", "deployment_failed", 48 * time.Hour},
	} {
		flags, err := deploymentFlags(row, projectedObservation{Deployment: &contract.Deployment{
			Commit: "abc", CheckName: "Tests", State: test.state}}, closed.Add(test.age))
		if err != nil {
			t.Fatal(err)
		}
		kind := ""
		if len(flags) > 0 {
			kind = flags[0].Kind
		}
		if kind != test.kind || len(flags) > 1 {
			t.Errorf("%s after %s raised %+v, want %q", test.state, test.age, flags, test.kind)
		}
	}
}

type openWorkTx struct {
	storage.Tx
	oldest *string
}

func (tx openWorkTx) OldestOpenWork() (*string, error) { return tx.oldest, nil }

func TestProblemsReachTheOwnerOnlyWithoutALiveCaptain(t *testing.T) {
	now := timestamp(time.Now())
	live := pickupContext{Live: map[string]storage.Captain{"live": {}}}
	for _, test := range []struct {
		name    string
		oldest  *string
		current pickupContext
		kind    string
		notify  bool
	}{
		{"open work", &now, pickupContext{}, "", true},
		{"closed work with a failed deployment", nil, pickupContext{}, "deployment_failed", true},
		{"closed work with only a stale Captain", nil, pickupContext{}, "captain_stale", false},
		{"closed work with only a session left open", nil, pickupContext{}, "orphan_session", false},
		{"nothing to do", nil, pickupContext{}, "", false},
		{"live Captain", &now, live, "deployment_failed", false},
	} {
		known := []FlagView{}
		if test.kind != "" {
			known = append(known, FlagView{Kind: test.kind, FirstSeen: now})
		}
		flags, err := noLiveCaptainFlags(openWorkTx{oldest: test.oldest}, test.current, known)
		if err != nil || (len(flags) == 1 && flags[0].NotifyOwner) != test.notify {
			t.Errorf("%s: %v %v", test.name, flags, err)
		}
	}
}

func TestStartupPromptLastsOnlyWhileItsWriterIsUnconfirmed(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	ctx := context.Background()
	if _, err := app.RaiseFlag(ctx, contract.Flag{FlagKey: contract.FlagKey{Kind: writerStartupPrompt, ItemID: "up",
		ExecutionID: "execution"}, Reason: "Waiting", Recovery: "Answer", NotifyOwner: true}); err != nil {
		t.Fatal(err)
	}
	shown := func() (found bool) {
		t.Helper()
		if err := app.Store.Read(ctx, func(tx storage.Tx) error {
			flags, err := executionFlags(tx, time.Now(), "", nil)
			for _, flag := range flags {
				found = found || flag.Kind == writerStartupPrompt && flag.NotifyOwner
			}
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return found
	}
	if shown() {
		t.Fatal("shown without a writer")
	}
	stamp := timestamp(time.Now())
	if _, err := db.Exec(`INSERT INTO writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at)
		VALUES ('starting','execution','up','captain','claude-code','startup-nonce-0001','startup-digest','launching',?)`, stamp); err != nil {
		t.Fatal(err)
	}
	if !shown() {
		t.Fatal("hidden while the writer is unconfirmed")
	}
	for _, change := range []string{"confirmed_at", "confirmed_at=NULL,ended_at"} {
		if _, err := db.Exec("UPDATE writers SET "+change+"=? WHERE id='starting'", stamp); err != nil {
			t.Fatal(err)
		}
		if shown() {
			t.Errorf("still shown after %s was set", change)
		}
	}
}

func TestEscalationNeedsALiveCaptainAndRecordsWhoEscalated(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	ctx := context.Background()
	now := time.Now()
	for _, row := range []struct {
		id, state string
		heartbeat time.Time
	}{{"successor", "active", now}, {"ended", "ended", now}, {"silent", "active", now.Add(-48 * time.Hour)}} {
		if _, err := db.Exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at)
			VALUES (?,?,'synthetic-charter',?,?,?)`, row.id, "session-"+row.id, row.state,
			timestamp(row.heartbeat), timestamp(row.heartbeat)); err != nil {
			t.Fatal(err)
		}
	}
	key := func(captain string) contract.FlagKey {
		return contract.FlagKey{Kind: ownerAction, ItemID: "up", ExecutionID: "execution", CaptainID: captain}
	}
	escalate := func(captain, reason string) error {
		_, err := app.RaiseFlag(ctx, contract.Flag{FlagKey: key(captain), Reason: reason, Recovery: "Choose", NotifyOwner: true})
		return err
	}
	open := func() []storage.FlagRecord {
		t.Helper()
		var rows []storage.FlagRecord
		if err := app.Store.Read(ctx, func(tx storage.Tx) error {
			var err error
			rows, err = tx.StoredFlags("execution")
			return err
		}); err != nil {
			t.Fatal(err)
		}
		return rows
	}
	refused := []string{"", "unknown", "ended", "silent"}
	for _, captain := range refused {
		if err := escalate(captain, "problem"); err == nil {
			t.Errorf("Captain %q escalated without being live", captain)
		}
	}
	if rows := open(); len(rows) != 0 {
		t.Fatal("a refused escalation was stored", rows)
	}
	// An escalation stored before the Captain was recorded is taken over, not duplicated.
	if _, err := db.Exec(`INSERT INTO flags VALUES (?,'up','execution','','old','Choose',1,'2026-12-01T00:00:00.000000+00:00','stamp')`,
		ownerAction); err != nil {
		t.Fatal(err)
	}
	for _, captain := range []string{"captain", "successor"} {
		if err := escalate(captain, "from "+captain); err != nil {
			t.Fatal(err)
		}
		if rows := open(); len(rows) != 1 || rows[0].CaptainID != captain || rows[0].Reason != "from "+captain ||
			rows[0].FirstSeen != "2026-12-01T00:00:00.000000+00:00" {
			t.Fatal("the escalation does not name its latest Captain once", rows)
		}
	}
	for _, captain := range refused {
		if _, err := app.ClearFlag(ctx, key(captain)); err == nil {
			t.Errorf("Captain %q cleared an escalation without being live", captain)
		}
	}
	if _, err := app.ClearFlag(ctx, key("captain")); err != nil || len(open()) != 0 {
		t.Fatal("a live Captain could not clear another Captain's escalation", err)
	}
}
