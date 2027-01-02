package pgadmin

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func importSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	path, db := testdb.New(t)
	populateImportSource(t, path, db, "INSERT INTO dispatch_settings VALUES(1,0,10,5)")
	for _, statement := range []string{
		"INSERT INTO dispatch_pauses (runtime,account,reason,paused_at,resume_at) VALUES('codex','','Quota exhausted','" +
			testdb.QueryTime + "','" + testdb.QueryTime + "')",
		"INSERT INTO issue_scout_cursors VALUES('repo','" + testdb.QueryTime + "',1)",
		"INSERT INTO provider_quotas VALUES('codex','funded','captain','" + testdb.QueryTime + "','" + testdb.QueryTime +
			`','{"status":"observed"}','Quota low')`,
		"INSERT INTO quota_settings VALUES(1,10)",
		"INSERT INTO merge_authorizations (id,scope,subject,granted_by,granted_at) VALUES('grant','runtime','codex','owner','" +
			testdb.QueryTime + "')",
		"INSERT INTO merge_requests (id,execution_id,pr_url,head,status,authorization_id,requested_at,updated_at) " +
			"SELECT 'merge',id,'https://github.com/example/repo/pull/1','head','started','grant','" + testdb.QueryTime + "','" +
			testdb.QueryTime + "' FROM executions LIMIT 1",
	} {
		if _, err := db.Exec(statement); err != nil {
			t.Fatal(err)
		}
	}
	return path, db
}

// schema27ImportSource is a canonical schema27 store, whose pauses predate resume times.
func schema27ImportSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	path, db := testdb.NewFromSchema(t, testdb.SchemaAt(t, 27))
	populateImportSource(t, path, db, "INSERT INTO dispatch_settings VALUES(1,0,10,5)")
	if _, err := db.Exec("INSERT INTO dispatch_pauses VALUES('codex','','Quota exhausted','" + testdb.QueryTime + "')"); err != nil {
		t.Fatal(err)
	}
	return path, db
}

// schema28ImportSource is a canonical schema28 store, which predates provider quotas.
func schema28ImportSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	path, db := testdb.NewFromSchema(t, testdb.SchemaAt(t, 28))
	populateImportSource(t, path, db, "INSERT INTO dispatch_settings VALUES(1,0,10,5)")
	return path, db
}

// schema26ImportSource is a canonical schema26 store, which predates dispatch_pauses.
func schema26ImportSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	path, db := testdb.NewFromSchema(t, testdb.SchemaAt(t, 26))
	populateImportSource(t, path, db, "INSERT INTO dispatch_settings VALUES(1,0,10,5)")
	return path, db
}

// retainedImportSource derives the documented retained-26 variant exactly
// from canonical schema26 DDL; no live data or private schema is read.
func retainedImportSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	ddl := testdb.SchemaAt(t, 26)
	for _, change := range [][2]string{
		{`pickup_json TEXT NOT NULL DEFAULT '{"repositories":{}}',`, `pickup_json TEXT NOT NULL DEFAULT '{"repositories":{},"runner_id":null}',`},
		{"        paused INTEGER NOT NULL CHECK (paused IN (0, 1)),\n", "        paused INTEGER NOT NULL CHECK (paused IN (0, 1)),\n        aging_seconds INTEGER NOT NULL CHECK (aging_seconds > 0),\n"},
		{"        queue_repository TEXT REFERENCES repositories(id),\n", "        queue_repository TEXT REFERENCES repositories(id),\n        queue_affinity TEXT NOT NULL DEFAULT '',\n"},
		{"(queue_repository, queue_priority, ready_since, item_id, id)", "(queue_repository, queue_affinity, queue_priority, ready_since, item_id, id)"},
		{"(queue_repository, queue_priority, stage, ready_since, item_id, id)", "(queue_repository, queue_affinity, queue_priority, stage, ready_since, item_id, id)"},
	} {
		if strings.Count(ddl, change[0]) != 1 {
			t.Fatalf("canonical DDL no longer contains %q exactly once", change[0])
		}
		ddl = strings.Replace(ddl, change[0], change[1], 1)
	}
	ddl += "\nCREATE INDEX github_observations_latest ON github_observations (execution_id, last_observed_at);\n"
	path, db := testdb.NewFromSchema(t, ddl)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	identity, err := sqlite.SchemaIdentity(context.Background(), tx)
	tx.Rollback()
	if err != nil || identity != sourceSchema26Retained {
		t.Fatal("synthetic retained-26 fixture does not match the documented identity", identity, err)
	}
	populateImportSource(t, path, db, "INSERT INTO dispatch_settings(id,paused,aging_seconds,max_writers,max_building_writers) VALUES(1,0,86400,10,5)")
	for _, statement := range []string{
		"UPDATE executions SET queue_affinity='@writer' WHERE id='execution'",
		"UPDATE executions SET queue_affinity='direct-hold' WHERE id='up-execution'",
	} {
		if result, err := db.Exec(statement); err != nil {
			t.Fatal(err)
		} else if n, _ := result.RowsAffected(); n != 1 {
			t.Fatal("retained fixture affinity row missing", statement)
		}
	}
	return path, db
}

func populateImportSource(t *testing.T, path string, db *sql.DB, dispatch string) {
	t.Helper()
	for _, statement := range []string{
		dispatch,
		"INSERT INTO dependency_audit VALUES(1,NULL)",
		"INSERT INTO issue_scout_settings(id) VALUES(1)",
		"INSERT INTO operator_change VALUES('opaque')",
	} {
		if _, err := db.Exec(statement); err != nil {
			t.Fatal(err)
		}
	}
	for _, scope := range []string{
		"intake", "captain", "captain-action:item", "display-title:item", "cancel:item:execution",
		"close-failure:item:execution", "retry-finalization:item:execution", "reply:item:execution",
		"result:item:execution", "stop_confirmed:item:execution", "issue-scout:pass",
		"issue-scout-failure:pass", "steer:item:execution", "rerun:item:execution",
	} {
		if _, err := db.Exec("INSERT INTO request_receipts VALUES(?,?,?,?)", scope, "synthetic-key", "original-digest", "{ \"exact\" : [1e0,null,\"\\u0000🚀\"] }"); err != nil {
			t.Fatal(err)
		}
	}
	var version int
	if err := db.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
		t.Fatal(err)
	}
	// The typed seed store opens only the current version; historical fixtures
	// borrow it for seeding and keep their own version identity.
	if _, err := db.Exec(fmt.Sprintf("PRAGMA user_version=%d", sqlite.SchemaVersion)); err != nil {
		t.Fatal(err)
	}
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Write(context.Background(), testdb.SeedQueries); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(fmt.Sprintf("PRAGMA user_version=%d", version)); err != nil {
		t.Fatal(err)
	}
	// Supplement the typed-query fixture with history, ended identities, all
	// receipt scopes and durable recovery state. No live data is read.
	for _, statement := range []string{
		`UPDATE transition_history SET details_json='{"question":"Q\u0000🚀","reply":null}' WHERE execution_id='execution' AND version=1`,
		`INSERT INTO reports VALUES('closed-execution','stored report')`,
		`INSERT INTO dependency_refresh_jobs VALUES('upstream','cursor',9223372036854775000)`,
		`INSERT INTO reconciler_heartbeats VALUES('synthetic-runner','` + testdb.QueryTime + `')`,
		`INSERT INTO issue_scout_decisions VALUES('repo',1,'fingerprint','ignore','owner','` + testdb.QueryTime + `')`,
		`INSERT INTO flags VALUES('synthetic','item','execution','captain','reason','retry',0,'` + testdb.QueryTime + `','` + testdb.QueryTime + `')`,
		`UPDATE operator_progress SET revision_round=17,last_advanced_at='historical',wait_since='historical' WHERE execution_id='execution'`,
		`INSERT INTO attempts VALUES('ended-attempt','closed-execution','delivery','` + testdb.QueryTime + `','` + testdb.QueryTime + `')`,
		`INSERT INTO writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,ended_at,building,capacity_revision)
		 VALUES('ended-writer','closed-execution','closed-item','captain','test','ended-nonce','ended-token','stopped','` + testdb.QueryTime + `','` + testdb.QueryTime + `',0,42)`,
		`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at) VALUES('ended-captain','ended-native','revision','ended','` + testdb.QueryTime + `','` + testdb.QueryTime + `')`,
		`INSERT INTO session_archives VALUES('archived-session','archived','verified','owner','` + testdb.QueryTime + `')`,
		`INSERT INTO item_titles VALUES('item',2,NULL,'owner','` + testdb.QueryTime + `')`,
		`INSERT INTO request_receipts VALUES('captain-removal','ended-captain','digest','{ "removed" : true }')`,
	} {
		if _, err := db.Exec(statement); err != nil {
			t.Fatalf("synthetic supplemental fixture: %v", err)
		}
	}
	// Sparse rowids and equal timestamps prove explicit insertion precedence
	// survives rather than being reconstructed from IDs or timestamps.
	if _, err := db.Exec("UPDATE captains SET rowid=rowid+50"); err != nil {
		t.Fatal(err)
	}
}

func TestCanonicalImportIdentity(t *testing.T) {
	for version := sqlite.OldestUpgradableVersion; version <= sqlite.SchemaVersion; version++ {
		_, db := testdb.NewFromSchema(t, testdb.SchemaAt(t, version))
		tx, err := db.Begin()
		if err != nil {
			t.Fatal(err)
		}
		actual, err := sqlite.SchemaIdentity(context.Background(), tx)
		tx.Rollback()
		if want := sqlite.CanonicalIdentity(version); err != nil || actual != want {
			t.Fatal("canonical schema identity changed; review exhaustive mapping", actual, want, err)
		}
	}
}

func TestSourceInventoryPreservesOrderAndFindsNewTables(t *testing.T) {
	_, db := testdb.New(t)
	if _, err := db.Exec(`CREATE TABLE a_future (id INTEGER PRIMARY KEY AUTOINCREMENT);
		CREATE TABLE additive_upgrades (version INTEGER PRIMARY KEY);
		CREATE TABLE sqliteXunhashed (id INTEGER PRIMARY KEY);`); err != nil {
		t.Fatal(err)
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	tables, err := sourceInventory(context.Background(), tx, sourceVariant{})
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, table := range tables {
		names = append(names, table.name)
	}
	if want := append(slices.Clone(historicalTableOrder), "a_future", "issue_scout_cursors", "merge_authorizations", "merge_requests"); !slices.Equal(names, want) {
		t.Fatalf("source tables = %v, want %v", names, want)
	}
}

func TestSchema26ImportLeavesDispatchPausesEmpty(t *testing.T) {
	ctx := context.Background()
	path, _ := schema26ImportSource(t)
	db, _ := fixture(t)
	result, err := ImportSQLite(ctx, db, path, "synthetic")
	if err != nil || result.SourceSchema != sqlite.CanonicalIdentity(26) {
		t.Fatal("canonical schema26 import refused", result.SourceSchema, err)
	}
	if _, exists := result.Tables["dispatch_pauses"]; exists {
		t.Fatal("schema26 import claimed a table its source lacks")
	}
	var pauses int
	if err := db.QueryRow("SELECT count(*) FROM phalanx.dispatch_pauses").Scan(&pauses); err != nil || pauses != 0 {
		t.Fatal("schema26 import populated dispatch pauses", pauses, err)
	}
}

func TestSchema27ImportKeepsPausesWithoutResumeTime(t *testing.T) {
	path, _ := schema27ImportSource(t)
	db, _ := fixture(t)
	result, err := ImportSQLite(context.Background(), db, path, "synthetic")
	if err != nil || result.SourceSchema != sqlite.CanonicalIdentity(27) || result.Tables["dispatch_pauses"].Rows != 1 {
		t.Fatal("canonical schema27 import refused", result.SourceSchema, err)
	}
	var unset int
	if err := db.QueryRow("SELECT count(*) FROM phalanx.dispatch_pauses WHERE resume_at IS NULL").Scan(&unset); err != nil || unset != 1 {
		t.Fatal("schema27 pause gained a resume time", unset, err)
	}
}

func TestSchema28ImportLeavesProviderQuotasEmpty(t *testing.T) {
	ctx := context.Background()
	path, _ := schema28ImportSource(t)
	db, _ := fixture(t)
	result, err := ImportSQLite(ctx, db, path, "synthetic")
	if err != nil || result.SourceSchema != sqlite.CanonicalIdentity(28) {
		t.Fatal("canonical schema28 import refused", result.SourceSchema, err)
	}
	for _, table := range []string{"provider_quotas", "quota_settings"} {
		if _, exists := result.Tables[table]; exists {
			t.Fatal("schema28 import claimed a table its source lacks", table)
		}
		var rows int
		if err := db.QueryRow("SELECT count(*) FROM phalanx." + table).Scan(&rows); err != nil || rows != 0 {
			t.Fatal("schema28 import populated", table, rows, err)
		}
	}
}

func TestSQLiteImportStartsWithEscapedCancellationReason(t *testing.T) {
	ctx := t.Context()
	db, dsn := fixture(t)
	path, source := importSource(t)
	const details = `{"reason":"Imported reason\u0000"}`
	if _, err := source.Exec(`UPDATE transition_history SET event='cancel',details_json=?
		WHERE execution_id='execution' AND version=1`, details); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(ctx, db, path, "synthetic"); err != nil {
		t.Fatal(err)
	}
	store, err := postgres.Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	if err := application.New(store).StartReconciliation(ctx); err != nil {
		t.Fatal(err)
	}
	var stored []byte
	if err := db.QueryRow(`SELECT details_json FROM phalanx.transition_history
		WHERE execution_id=$1 AND version=1`, []byte("execution")).Scan(&stored); err != nil || string(stored) != details {
		t.Fatalf("imported cancellation changed: %q, %v", stored, err)
	}
}

func TestSQLiteImportAtomicReplayAndCurrentDataBackup(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	path, source := importSource(t)
	// Exercise INTEGER-backed full-briefing import and its PostgreSQL bigint mapping.
	if _, err := source.Exec(`INSERT INTO captain_briefings
		(captain_id,issued_revision,pending_revision,pending_authority,pending_digest,
		pending_snapshot_json,pending_payload_json,pending_full,updated_at)
		VALUES('ended-captain',1,1,'synthetic-authority','synthetic-digest',
		'{"revision":1}','{"briefing":"full"}',1,?)`, testdb.QueryTime); err != nil {
		t.Fatal("seed full briefing for import", err)
	}
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	injected := errors.New("synthetic mid-import interruption")
	_, err = importSQLite(ctx, db, path, "synthetic-tool-head", func(table string, _ *sql.Tx) error {
		if table == "executions" {
			return injected
		}
		return nil
	})
	if !errors.Is(err, injected) {
		t.Fatal("injected partial import did not roll back", err)
	}
	var exists bool
	if err := db.QueryRow("SELECT to_regnamespace('phalanx') IS NOT NULL").Scan(&exists); err != nil || exists {
		t.Fatal("partial import schema persisted", err)
	}
	result, err := ImportSQLite(ctx, db, path, "synthetic-tool-head")
	if err != nil {
		t.Fatal(err)
	}
	for table, digest := range result.Tables {
		if digest.Rows == 0 {
			t.Errorf("synthetic fixture does not exercise table %s", table)
		}
	}
	var importedFull int64
	if err := db.QueryRow("SELECT pending_full FROM phalanx.captain_briefings WHERE captain_id=$1",
		[]byte("ended-captain")).Scan(&importedFull); err != nil || importedFull != 1 {
		t.Fatal("full briefing import changed pending_full", importedFull, err)
	}
	replayed, err := ImportSQLite(ctx, db, path, "different-retry-tool-head")
	if err != nil || !reflect.DeepEqual(result, replayed) {
		t.Fatal("exact source receipt replay changed", err)
	}
	after, err := os.ReadFile(path)
	if err != nil || string(before) != string(after) {
		t.Fatal("source file changed during import", err)
	}
	if _, err := source.Exec("INSERT INTO request_receipts VALUES('changed','source','digest','{}')"); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(ctx, db, path, "synthetic"); err == nil || !strings.Contains(err.Error(), "changed source") {
		t.Fatal("changed source reused prior success", err)
	}
	// Advance current PostgreSQL state after import, then restore to a NEW
	// database and prove these writes, exact bytes and sequence heads survive.
	store, err := postgres.Open(ctx, dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	pendingRevision := int64(1)
	authority, digest := "synthetic-authority", "synthetic-digest"
	snapshot, payload := `{"revision":1}`, `{"briefing":"full"}`
	var persisted storage.CaptainBriefing
	if err := store.Write(ctx, func(tx storage.Tx) error {
		briefing := storage.CaptainBriefing{
			CaptainID: "ended-captain", IssuedRevision: pendingRevision, PendingRevision: &pendingRevision,
			PendingAuthority: &authority, PendingDigest: &digest, PendingSnapshotJSON: &snapshot,
			PendingPayloadJSON: &payload, PendingFull: true, UpdatedAt: testdb.QueryTime,
		}
		if err := tx.SaveCaptainBriefing(briefing); err != nil {
			return err
		}
		persisted, err = tx.CaptainBriefing(briefing.CaptainID)
		if err != nil {
			return err
		}
		return tx.SaveReceipt("post-import-runtime", "key", "digest", "{ \"runtime\" : true }")
	}); err != nil {
		t.Fatal(err)
	}
	if !persisted.PendingFull {
		t.Fatal("PostgreSQL briefing storage lost the full-reconciliation flag")
	}
	store.Close()
	exec(t, db, "INSERT INTO phalanx.request_receipts(scope,idempotency_key,request_digest,response_json) VALUES($1,$2,$3,$4)",
		[]byte("post-import"), []byte("key"), []byte("digest"), []byte("{ \"survived\" : \"\\u0000🚀\" }"))
	exec(t, db, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES($1,$2,$3)", []byte("later"), []byte("https://example.invalid/later"), []byte(testdb.QueryTime))
	directory := os.Getenv("PHALANX_PG_BIN")
	if directory == "" {
		t.Fatal("PHALANX_PG_BIN required for disposable backup/restore acceptance")
	}
	backup := filepath.Join(t.TempDir(), "backup")
	saved, err := Backup(ctx, db, dsn, backup, directory, "synthetic-tool-head")
	if err != nil {
		t.Fatal(err)
	}
	restored, restoredDSN := fixture(t)
	verified, err := Restore(ctx, restored, restoredDSN, backup, directory)
	if err != nil || !reflect.DeepEqual(saved, verified) {
		t.Fatal("current-data restore verification failed", err)
	}
	restarted, err := postgres.Open(ctx, restoredDSN, 1)
	if err != nil {
		t.Fatal("restored runtime cannot restart", err)
	}
	restarted.Close()
	exec(t, restored, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES($1,$2,$3)",
		[]byte("after-restore"), []byte("https://example.invalid/after-restore"), []byte(testdb.QueryTime))
	var receipt []byte
	if err := restored.QueryRow("SELECT response_json FROM phalanx.request_receipts WHERE scope=$1", []byte("post-import")).Scan(&receipt); err != nil ||
		string(receipt) != "{ \"survived\" : \"\\u0000🚀\" }" {
		t.Fatal("post-import writes lost", err)
	}
	evidence, err := json.Marshal(map[string]any{
		"import": result, "current_data_backup": saved,
		"half_import_rolled_back": true, "original_sqlite_bytes_unchanged": true,
		"post_import_receipt_restored": true,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("PG07_IMPORT_RECOVERY %s", evidence)
}

func TestImportSourceExclusionAndValidation(t *testing.T) {
	path, db := testdb.New(t)
	target, _ := fixture(t)
	owner, err := sqlite.Lock(path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = ImportSQLite(context.Background(), target, path, "test")
	owner.Close()
	if err == nil || !strings.Contains(err.Error(), "ownership") {
		t.Fatal("live source accepted", err)
	}
	if _, err := db.Exec("PRAGMA user_version=25"); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(context.Background(), target, path, "test"); err == nil {
		t.Fatal("incompatible source accepted")
	}
	if _, err := db.Exec("PRAGMA user_version=29; INSERT INTO attempts VALUES('orphan','missing','development','time',NULL)"); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(context.Background(), target, path, "test"); err == nil || !strings.Contains(err.Error(), "foreign key") {
		t.Fatal("source FK corruption accepted", err)
	}
	if _, err := db.Exec("DELETE FROM attempts; CREATE INDEX unexpected ON attempts(stage)"); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(context.Background(), target, path, "test"); err == nil || !strings.Contains(err.Error(), "DDL identity") {
		t.Fatal("source schema drift accepted", err)
	}
}

func TestImportRefusesNonemptyLiveAndInconsistentProjection(t *testing.T) {
	ctx := context.Background()
	path, source := importSource(t)
	db, dsn := fixture(t)
	initialize(t, db)
	if _, err := ImportSQLite(ctx, db, path, "test"); err == nil {
		t.Fatal("initialized nonempty target accepted")
	}
	live, err := postgres.Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(ctx, db, path, "test"); err == nil || !strings.Contains(err.Error(), "other connections") {
		t.Fatal("live target accepted", err)
	}
	live.Close()
	empty, _ := fixture(t)
	if _, err := source.Exec("UPDATE operator_pr SET number=777"); err != nil {
		t.Fatal(err)
	}
	if _, err := ImportSQLite(ctx, empty, path, "test"); err == nil || !strings.Contains(err.Error(), "PR projection") {
		t.Fatal("inconsistent source projection accepted", err)
	}
	var exists bool
	if err := empty.QueryRow("SELECT to_regnamespace('phalanx') IS NOT NULL").Scan(&exists); err != nil || exists {
		t.Fatal("projection verification failure persisted target", err)
	}
}

func TestRestoreFailureFencesAndBackupVersionRefusal(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	directory := os.Getenv("PHALANX_PG_BIN")
	if directory == "" {
		t.Fatal("PHALANX_PG_BIN required for disposable backup/restore acceptance")
	}
	path := filepath.Join(t.TempDir(), "backup")
	manifest, err := Backup(ctx, db, dsn, path, directory, "synthetic")
	if err != nil {
		t.Fatal(err)
	}
	target, targetDSN := fixture(t)
	saveManifest := func() {
		t.Helper()
		raw, err := json.Marshal(manifest)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(path, "manifest.json"), raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	manifest.Postgres = 18
	saveManifest()
	if _, err := Restore(ctx, target, targetDSN, path, directory); err == nil || !strings.Contains(err.Error(), "incompatible") {
		t.Fatal("incompatible backup accepted", err)
	}
	manifest.Postgres = 17
	manifest.Tables["repositories"] = TableDigest{Rows: 99, SHA256: strings.Repeat("0", 64)}
	saveManifest()
	if _, err := Restore(ctx, target, targetDSN, path, directory); err == nil || !strings.Contains(err.Error(), "digests differ") {
		t.Fatal("restore corruption not fenced", err)
	}
	if runtime, err := postgres.Open(ctx, targetDSN, 1); err == nil {
		runtime.Close()
		t.Fatal("runtime opened unverified restored data")
	}
	if _, err := Restore(ctx, target, targetDSN, path, directory); err == nil || !strings.Contains(err.Error(), "nonempty") {
		t.Fatal("partial restore reused target", err)
	}
	// A checked tool failure also retains the committed fence, even before
	// pg_restore creates the application schema.
	another, anotherDSN := fixture(t)
	if err := os.WriteFile(filepath.Join(path, "database.dump"), []byte("synthetic corrupt archive"), 0600); err != nil {
		t.Fatal(err)
	}
	manifest.DumpSHA256, err = fileDigest(filepath.Join(path, "database.dump"))
	if err != nil {
		t.Fatal(err)
	}
	saveManifest()
	if _, err := Restore(ctx, another, anotherDSN, path, directory); err == nil {
		t.Fatal("invalid archive accepted")
	}
	var fenced bool
	if err := another.QueryRow("SELECT to_regclass('public.phalanx_restore_fence') IS NOT NULL").Scan(&fenced); err != nil || !fenced {
		t.Fatal("failed tool left an unfenced target", err)
	}
}

func TestRetainedSchema26ImportIsLossless(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	path, source := retainedImportSource(t)
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	result, err := ImportSQLite(ctx, db, path, "synthetic-tool-head")
	if err != nil {
		t.Fatal(err)
	}
	if result.SourceVariant != "retained-26" || result.SourceSchema != sourceSchema26Retained {
		t.Fatal("retained variant not recorded", result.SourceVariant, result.SourceSchema)
	}
	for table, digest := range result.Tables {
		if result.TargetTables[table] != digest {
			t.Fatal("retained import digest differs", table)
		}
	}
	rows, err := db.Query("SELECT execution_id, queue_affinity FROM phalanx.retained_execution_affinity ORDER BY execution_id")
	if err != nil {
		t.Fatal(err)
	}
	affinities := map[string]string{}
	for rows.Next() {
		var id, affinity []byte
		if err := rows.Scan(&id, &affinity); err != nil {
			t.Fatal(err)
		}
		affinities[string(id)] = string(affinity)
	}
	rows.Close()
	var executions int
	if err := source.QueryRow("SELECT count(*) FROM executions").Scan(&executions); err != nil {
		t.Fatal(err)
	}
	if len(affinities) != executions || affinities["execution"] != "@writer" || affinities["up-execution"] != "direct-hold" || affinities["closed-execution"] != "" {
		t.Fatal("retained queue_affinity values not preserved exactly", affinities)
	}
	var aging int64
	if err := db.QueryRow("SELECT aging_seconds FROM phalanx.retained_dispatch_aging WHERE id=1").Scan(&aging); err != nil || aging != 86400 {
		t.Fatal("retained aging_seconds not preserved", aging, err)
	}
	replayed, err := ImportSQLite(ctx, db, path, "different-retry-tool-head")
	if err != nil || !reflect.DeepEqual(result, replayed) {
		t.Fatal("retained receipt replay changed", err)
	}
	after, err := os.ReadFile(path)
	if err != nil || string(before) != string(after) {
		t.Fatal("source file changed during import", err)
	}
	directory := os.Getenv("PHALANX_PG_BIN")
	if directory == "" {
		t.Fatal("PHALANX_PG_BIN required for disposable backup/restore acceptance")
	}
	backup := filepath.Join(t.TempDir(), "backup")
	saved, err := Backup(ctx, db, dsn, backup, directory, "synthetic-tool-head")
	if err != nil {
		t.Fatal(err)
	}
	for _, table := range []string{"retained_execution_affinity", "retained_dispatch_aging"} {
		if saved.Tables[table].Rows == 0 {
			t.Fatal("backup omitted preserved retained values", table)
		}
	}
	restored, restoredDSN := fixture(t)
	verified, err := Restore(ctx, restored, restoredDSN, backup, directory)
	if err != nil || !reflect.DeepEqual(saved, verified) {
		t.Fatal("retained restore verification failed", err)
	}
	restarted, err := postgres.Open(ctx, restoredDSN, 1)
	if err != nil {
		t.Fatal("restored retained import cannot restart runtime", err)
	}
	restarted.Close()
}

func TestRetainedSchema26ImportFailsClosed(t *testing.T) {
	ctx := context.Background()
	path, _ := retainedImportSource(t)
	db, _ := fixture(t)
	// A preserved value diverging from its source row fails verification and
	// rolls back the whole import.
	_, err := importSQLite(ctx, db, path, "synthetic", func(table string, tx *sql.Tx) error {
		if table != "executions" {
			return nil
		}
		changed, err := tx.ExecContext(ctx, "UPDATE phalanx.retained_execution_affinity SET queue_affinity=$1 WHERE execution_id=$2", []byte("tampered"), []byte("execution"))
		if err != nil {
			return err
		}
		if n, _ := changed.RowsAffected(); n != 1 {
			return errors.New("synthetic tamper missed preserved row")
		}
		return nil
	})
	if err == nil || !strings.Contains(err.Error(), "digests differ") {
		t.Fatal("divergent preserved value accepted", err)
	}
	assertNoSchema(t, db)

	// Retained-26 plus any further drift is still refused before writes.
	drifted, source := retainedImportSource(t)
	if _, err := source.Exec("CREATE INDEX unexpected ON attempts(stage)"); err != nil {
		t.Fatal(err)
	}
	empty, _ := fixture(t)
	if _, err := ImportSQLite(ctx, empty, drifted, "synthetic"); err == nil || !strings.Contains(err.Error(), "DDL identity") {
		t.Fatal("retained variant with extra drift accepted", err)
	}
	assertNoSchema(t, empty)

	// Canonical sources keep their exact mapping and never populate the
	// preservation tables.
	canonical, _ := importSource(t)
	plain, _ := fixture(t)
	result, err := ImportSQLite(ctx, plain, canonical, "synthetic")
	if err != nil || result.SourceVariant != "" || result.SourceSchema != sqlite.CanonicalIdentity(sqlite.SchemaVersion) {
		t.Fatal("canonical import changed", result.SourceVariant, err)
	}
	var preserved int
	if err := plain.QueryRow("SELECT (SELECT count(*) FROM phalanx.retained_execution_affinity)+(SELECT count(*) FROM phalanx.retained_dispatch_aging)").Scan(&preserved); err != nil || preserved != 0 {
		t.Fatal("canonical import populated retained tables", preserved, err)
	}
}

func assertNoSchema(t *testing.T, db *sql.DB) {
	t.Helper()
	var exists bool
	if err := db.QueryRow("SELECT to_regnamespace('phalanx') IS NOT NULL").Scan(&exists); err != nil || exists {
		t.Fatal("failed import persisted target schema", err)
	}
}
