package postgres

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/instancelock"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func importSource(t *testing.T) (string, *sql.DB) {
	t.Helper()
	path, db := testdb.New(t)
	for _, statement := range []string{
		"INSERT INTO dispatch_settings VALUES(1,0,10,5)",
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
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Write(context.Background(), seedQueries); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}
	// Supplement the typed-query fixture with history, ended identities, all
	// receipt scopes and durable recovery state. No live data is read.
	for _, statement := range []string{
		`UPDATE transition_history SET details_json='{"question":"Q\u0000🚀","reply":null}' WHERE execution_id='execution' AND version=1`,
		`INSERT INTO reports VALUES('closed-execution','stored report')`,
		`INSERT INTO dependency_refresh_jobs VALUES('upstream','cursor',9223372036854775000)`,
		`INSERT INTO reconciler_heartbeats VALUES('synthetic-runner','` + queryTime + `')`,
		`INSERT INTO issue_scout_decisions VALUES('repo',1,'fingerprint','ignore','owner','` + queryTime + `')`,
		`INSERT INTO flags VALUES('synthetic','item','execution','captain','reason','retry',0,'` + queryTime + `','` + queryTime + `')`,
		`UPDATE operator_progress SET revision_round=17,last_advanced_at='historical',wait_since='historical' WHERE execution_id='execution'`,
		`INSERT INTO attempts VALUES('ended-attempt','closed-execution','delivery','` + queryTime + `','` + queryTime + `')`,
		`INSERT INTO writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,ended_at,building,capacity_revision)
		 VALUES('ended-writer','closed-execution','closed-item','captain','test','ended-nonce','ended-token','stopped','` + queryTime + `','` + queryTime + `',0,42)`,
		`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at) VALUES('ended-captain','ended-native','revision','ended','` + queryTime + `','` + queryTime + `')`,
		`INSERT INTO session_archives VALUES('archived-session','archived','verified','owner','` + queryTime + `')`,
		`INSERT INTO item_titles VALUES('item',2,NULL,'owner','` + queryTime + `')`,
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
	return path, db
}

func TestCanonicalImportIdentity(t *testing.T) {
	_, db := testdb.New(t)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	actual, err := schemaIdentity(context.Background(), tx)
	if err != nil || actual != sourceSchema26 {
		t.Fatal("canonical schema26 identity changed; review exhaustive mapping", actual, err)
	}
	tables, err := sourceInventory(context.Background(), tx)
	if err != nil || len(tables) != 30 {
		t.Fatal(tables, err)
	}
}

func TestSQLiteImportAtomicReplayAndCurrentDataBackup(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	path, source := importSource(t)
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	injected := errors.New("synthetic mid-import interruption")
	_, err = importSQLite(ctx, db, path, "synthetic-tool-head", func(table string) error {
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
	store, err := Open(ctx, dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Write(ctx, func(tx storage.Tx) error {
		return tx.SaveReceipt("post-import-runtime", "key", "digest", "{ \"runtime\" : true }")
	}); err != nil {
		t.Fatal(err)
	}
	store.Close()
	exec(t, db, "INSERT INTO phalanx.request_receipts(scope,idempotency_key,request_digest,response_json) VALUES($1,$2,$3,$4)",
		[]byte("post-import"), []byte("key"), []byte("digest"), []byte("{ \"survived\" : \"\\u0000🚀\" }"))
	exec(t, db, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES($1,$2,$3)", []byte("later"), []byte("https://example.invalid/later"), []byte(queryTime))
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
	restarted, err := Open(ctx, restoredDSN, 1)
	if err != nil {
		t.Fatal("restored runtime cannot restart", err)
	}
	restarted.Close()
	exec(t, restored, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES($1,$2,$3)",
		[]byte("after-restore"), []byte("https://example.invalid/after-restore"), []byte(queryTime))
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
	owner, err := instancelock.Acquire(path)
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
	if _, err := db.Exec("PRAGMA user_version=26; INSERT INTO attempts VALUES('orphan','missing','development','time',NULL)"); err != nil {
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
	live, err := Open(ctx, dsn, 1)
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
	if runtime, err := Open(ctx, targetDSN, 1); err == nil {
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
