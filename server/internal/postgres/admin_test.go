package postgres

import (
	"bytes"
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/postgres/pgtest"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestConnectionSelection(t *testing.T) {
	t.Setenv("PGHOST", "foreign.invalid")
	t.Setenv("PGPORT", "6543")
	t.Setenv("PGUSER", "foreign")
	t.Setenv("PGDATABASE", "foreign")
	t.Setenv("PGPASSWORD", "do-not-inherit")
	t.Setenv("PGOPTIONS", "-c search_path=public")
	t.Setenv("PGPASSFILE", "must-not-read-this-file")
	t.Setenv("PGSSLCERT", "must-not-read-this-file")
	t.Setenv("PGSSLKEY", "must-not-read-this-file")
	config, err := ConnectionConfig("postgres://explicit@127.0.0.1/fixture?sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	if config.Host != "127.0.0.1" || config.Port != 5432 || config.User != "explicit" ||
		config.Database != "fixture" || config.Password != "" || config.RuntimeParams["options"] != "" {
		t.Fatal("connection inherited ambient identity or options")
	}
	for _, dsn := range []string{
		"", "host=127.0.0.1 password=secret", "postgres://u@127.0.0.1/db",
		"postgres://u@remote.invalid/db?sslmode=disable",
		"postgres://u@127.0.0.1/db?sslmode=disable&host=remote.invalid",
		"postgres://u@127.0.0.1/db?sslmode=disable&service=other",
		"postgres://u@127.0.0.1/db?sslmode=disable&database=foreign",
	} {
		if _, err := ConnectionConfig(dsn); err == nil || strings.Contains(err.Error(), "secret") {
			t.Errorf("unsafe selection accepted or disclosed: %q", dsn)
		}
		t.Setenv("PGSERVICE", "must-not-read-this-service")
		if _, err := ConnectionConfig("postgres://u@127.0.0.1/db?sslmode=disable"); err == nil {
			t.Fatal("ambient service selection not refused")
		}
	}
	err = Diagnostic("test", &pgconn.PgError{Code: "23505", Message: "secret", Detail: "private value"})
	if err.Error() != "test failed (PostgreSQL SQLSTATE 23505)" {
		t.Fatal(err)
	}
}

func fixture(t *testing.T) (*sql.DB, string) {
	t.Helper()
	return pgtest.Database(t, OpenAdmin, Diagnostic)
}

func initialize(t *testing.T, db *sql.DB) {
	t.Helper()
	if _, err := Admin(context.Background(), db, "initialize"); err != nil {
		t.Fatal(err)
	}
}

func exec(t *testing.T, db *sql.DB, query string, args ...any) {
	t.Helper()
	if _, err := db.Exec(query, args...); err != nil {
		t.Fatal(Diagnostic("test SQL", err))
	}
}

func TestPostgresSchemaInventory(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	_, sqlite := testdb.New(t)
	rows, err := sqlite.Query("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	tables := []string{}
	for rows.Next() {
		var table string
		if err := rows.Scan(&table); err != nil {
			t.Fatal(err)
		}
		tables = append(tables, table)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	for _, table := range tables {
		t.Run(table, func(t *testing.T) {
			source, err := sqlite.Query(`SELECT name,type FROM pragma_table_xinfo('` + table + `') ORDER BY cid`)
			if err != nil {
				t.Fatal(err)
			}
			defer source.Close()
			want := []string{}
			types := map[string]string{}
			for source.Next() {
				var column, kind string
				if err := source.Scan(&column, &kind); err != nil {
					t.Fatal(err)
				}
				want = append(want, column)
				types[column] = "bytea"
				if strings.HasSuffix(column, "_json") {
					types[column] = "text"
				}
				if kind == "INTEGER" {
					types[column] = "bigint"
				}
			}
			actual, err := db.Query(`SELECT column_name,data_type FROM information_schema.columns
				WHERE table_schema='phalanx' AND table_name=$1 AND column_name <> 'insertion_order' ORDER BY ordinal_position`, table)
			if err != nil {
				t.Fatal(Diagnostic("inspect target columns", err))
			}
			defer actual.Close()
			got := []string{}
			for actual.Next() {
				var column, kind string
				if err := actual.Scan(&column, &kind); err != nil {
					t.Fatal(err)
				}
				got = append(got, column)
				if kind != types[column] {
					t.Errorf("%s.%s type %s, expected %s", table, column, kind, types[column])
				}
			}
			if fmt.Sprint(want) != fmt.Sprint(got) {
				t.Fatalf("logical columns: want %v; got %v", want, got)
			}
			var sourceDDL string
			if err := sqlite.QueryRow("SELECT sql FROM sqlite_schema WHERE name=?", table).Scan(&sourceDDL); err != nil {
				t.Fatal(err)
			}
			var identity bool
			if err := db.QueryRow(`SELECT EXISTS(SELECT FROM information_schema.columns
				WHERE table_schema='phalanx' AND table_name=$1 AND column_name='insertion_order' AND is_identity='YES')`, table).Scan(&identity); err != nil {
				t.Fatal(err)
			}
			if identity == strings.Contains(sourceDDL, "WITHOUT ROWID") {
				t.Errorf("%s source insertion order not mapped", table)
			}
			var sourceFKs, targetFKs, targetChecks int
			if err := sqlite.QueryRow(`SELECT count(DISTINCT id) FROM pragma_foreign_key_list('` + table + `')`).Scan(&sourceFKs); err != nil {
				t.Fatal(err)
			}
			if err := db.QueryRow(`SELECT count(*) FILTER(WHERE contype='f'),count(*) FILTER(WHERE contype='c')
				FROM pg_constraint WHERE conrelid=to_regclass($1)`, "phalanx."+table).Scan(&targetFKs, &targetChecks); err != nil {
				t.Fatal(err)
			}
			sourceChecks := len(regexp.MustCompile(`(?i)\bCHECK\s*\(`).FindAllString(sourceDDL, -1))
			if sourceFKs != targetFKs || sourceChecks != targetChecks {
				t.Errorf("%s source/target FK counts %d/%d and CHECK counts %d/%d",
					table, sourceFKs, targetFKs, sourceChecks, targetChecks)
			}
		})
	}
	indexes, err := sqlite.Query("SELECT name FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL")
	if err != nil {
		t.Fatal(err)
	}
	defer indexes.Close()
	for indexes.Next() {
		var name string
		if err := indexes.Scan(&name); err != nil {
			t.Fatal(err)
		}
		var present bool
		if err := db.QueryRow("SELECT to_regclass($1) IS NOT NULL", "phalanx."+name).Scan(&present); err != nil || !present {
			t.Fatalf("missing source index %s: %v", name, err)
		}
	}
}

func TestPostgresRefusalsAndLedger(t *testing.T) {
	for _, object := range []string{
		"CREATE TABLE public.foreign_data(id integer)",
		"CREATE SCHEMA phalanx",
		"CREATE DOMAIN public.foreign_type AS text",
		"CREATE FUNCTION public.foreign_function() RETURNS integer LANGUAGE sql RETURN 1",
		"SELECT lo_create(12345)",
	} {
		t.Run(object, func(t *testing.T) {
			db, _ := fixture(t)
			exec(t, db, object)
			if _, err := Admin(context.Background(), db, "initialize"); err == nil || !strings.Contains(err.Error(), "refused") {
				t.Fatalf("foreign/partial initialization not refused: %v", err)
			}
		})
	}
	db, _ := fixture(t)
	initialize(t, db)
	if _, err := Admin(context.Background(), db, "initialize"); err == nil {
		t.Fatal("repeat initialize accepted")
	}
	for _, command := range []string{"version", "migrate"} {
		result, err := Admin(context.Background(), db, command)
		if err != nil || !result.Compatible || result.Version != SchemaVersion {
			t.Fatalf("%s: %+v %v", command, result, err)
		}
	}
	exec(t, db, "UPDATE phalanx.schema_migrations SET checksum=repeat('0',64)")
	if _, err := Admin(context.Background(), db, "migrate"); err == nil || !strings.Contains(err.Error(), "checksum") {
		t.Fatalf("drift not refused: %v", err)
	}
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range set {
		exec(t, db, "UPDATE phalanx.schema_migrations SET checksum=$1 WHERE version=$2", entry.checksum, entry.version)
	}
	exec(t, db, "UPDATE phalanx.schema_migrations SET version=99 WHERE version=(SELECT max(version) FROM phalanx.schema_migrations)")
	if _, err := Admin(context.Background(), db, "version"); err == nil || !strings.Contains(err.Error(), "unknown") {
		t.Fatalf("unknown version not refused: %v", err)
	}
}

func TestAdditiveLedgerKeepsEarlierBuildsServing(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	initialize(t, db)
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	prior := len(set)
	for prior > 0 && set[prior-1].additive {
		prior--
	}
	if prior > len(set)-2 {
		t.Fatal("migrations 006-008 must stay declared additive")
	}
	open := func(known []migration) *Store {
		t.Helper()
		store, err := Open(ctx, dsn, 2)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { store.Close() })
		store.set = known
		return store
	}
	earlier, current := open(set[:prior]), open(set)
	serves := func(store *Store) error {
		if err := store.Health(ctx); err != nil {
			return err
		}
		return store.Write(ctx, func(storage.Tx) error { return nil })
	}
	if err := serves(earlier); err != nil {
		t.Fatal("prior-schema build refused declared additive migrations", err)
	}
	if version, err := inspect(ctx, db, set[:prior]); err != nil || !version.Compatible ||
		version.Version != len(set) || version.Ahead != len(set)-prior {
		t.Fatalf("earlier build ledger view: %+v %v", version, err)
	}
	refused := func(name string) {
		t.Helper()
		if err := serves(earlier); err == nil || !strings.Contains(err.Error(), "unknown version or a gap") {
			t.Fatalf("%s: earlier build served: %v", name, err)
		}
		if err := serves(current); err != nil {
			t.Fatalf("%s: current build refused its own ledger: %v", name, err)
		}
	}

	exec(t, db, "UPDATE phalanx.schema_migrations SET additive=false WHERE version=$1", len(set))
	refused("undeclared newer migration")
	exec(t, db, "UPDATE phalanx.schema_migrations SET additive=true WHERE version=$1", len(set))

	exec(t, db, "DELETE FROM phalanx.schema_migrations WHERE version=$1", prior+1)
	if err := serves(earlier); err == nil || !strings.Contains(err.Error(), "unknown version or a gap") {
		t.Fatal("gapped ledger served", err)
	}
	exec(t, db, "INSERT INTO phalanx.schema_migrations(version,name,checksum,additive) VALUES ($1,$2,$3,true)",
		set[prior].version, set[prior].name, set[prior].checksum)

	exec(t, db, "ALTER TABLE phalanx.schema_migrations DROP COLUMN additive")
	refused("ledger predating declarations")
	if _, err := Admin(ctx, db, "migrate"); err != nil {
		t.Fatal(err)
	}
	if err := serves(earlier); err != nil {
		t.Fatal("migrate did not record released additive declarations", err)
	}

	future := len(set) + 1
	exec(t, db, "INSERT INTO phalanx.schema_migrations(version,name,checksum,additive) VALUES ($1,'migrations/future.sql',repeat('a',64),true)", future)
	for _, command := range []string{"version", "migrate"} {
		if version, err := Admin(ctx, db, command); err != nil || !version.Compatible || version.Version != future || version.Ahead != 1 {
			t.Fatalf("%s with a newer additive ledger: %+v %v", command, version, err)
		}
	}
	if err := serves(current); err != nil {
		t.Fatal("current build refused a newer additive ledger", err)
	}
	exec(t, db, "UPDATE phalanx.schema_migrations SET additive=false WHERE version=$1", future)
	if err := serves(current); err == nil || !strings.Contains(err.Error(), "unknown version or a gap") {
		t.Fatal("destructive newer migration served", err)
	}
	if _, err := Admin(ctx, db, "migrate"); err == nil {
		t.Fatal("migrate accepted a destructive newer ledger")
	}
}

func TestMigrateGrantsRuntimeRoleAsSuperuserAdmin(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	runtime := fmt.Sprintf("phx_additive_runtime_%d", time.Now().UnixNano())
	exec(t, db, `CREATE ROLE "`+runtime+`" NOLOGIN`)
	t.Cleanup(func() {
		exec(t, db, `DROP OWNED BY "`+runtime+`"`)
		exec(t, db, `DROP ROLE "`+runtime+`"`)
	})
	exec(t, db, `GRANT INSERT ON phalanx.executions TO "`+runtime+`"`)
	if _, err := Admin(context.Background(), db, "migrate"); err == nil {
		t.Fatal("migrate committed while a runtime role lacked grants")
	}
	if _, err := Admin(context.Background(), db, "migrate", runtime); err != nil {
		t.Fatal(err)
	}
	var granted bool
	if err := db.QueryRow(`SELECT has_table_privilege($1, 'phalanx.dispatch_pauses', 'UPDATE')
		AND NOT has_table_privilege($1, 'phalanx.schema_migrations', 'INSERT')`, runtime).Scan(&granted); err != nil || !granted {
		t.Fatal("runtime grants not exactly reapplied", err)
	}
}

func TestPostgresConnectionLossRollsBackMigration(t *testing.T) {
	db, _ := fixture(t)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if err := LockSchema(context.Background(), tx, true); err != nil {
		t.Fatal(err)
	}
	var pid int
	if err := tx.QueryRow("SELECT pg_backend_pid()").Scan(&pid); err != nil {
		t.Fatal(err)
	}
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(set[0].sql); err != nil {
		t.Fatal(Diagnostic("stage transactional DDL", err))
	}
	var terminated bool
	if err := db.QueryRow("SELECT pg_terminate_backend($1)", pid).Scan(&terminated); err != nil || !terminated {
		t.Fatal("could not interrupt own synthetic migration", Diagnostic("interrupt", err))
	}
	if err := tx.Commit(); err == nil {
		t.Fatal("interrupted migration reported commit success")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	for {
		var gone bool
		if err := db.QueryRowContext(ctx, "SELECT NOT EXISTS(SELECT FROM pg_stat_activity WHERE pid=$1)", pid).Scan(&gone); err != nil {
			t.Fatal(Diagnostic("wait for interrupted backend cleanup", err))
		}
		if gone {
			break
		}
		select {
		case <-ctx.Done():
			t.Fatal("interrupted backend did not finish cleanup")
		case <-time.After(20 * time.Millisecond):
		}
	}
	// A new administrator must find an entirely empty, initializable database.
	initialize(t, db)
}

func TestPostgresExclusiveAndTransactionalDDL(t *testing.T) {
	db, _ := fixture(t)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err := tx.Exec("SELECT pg_advisory_xact_lock($1)", SchemaLockKey); err != nil {
		t.Fatal(err)
	}
	if _, err := Admin(context.Background(), db, "initialize"); err == nil || !strings.Contains(err.Error(), "in use") {
		t.Fatalf("concurrent migrator not refused: %v", err)
	}
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(set[0].sql); err != nil {
		t.Fatal(Diagnostic("test interrupted migration", err))
	}
	if err := tx.Rollback(); err != nil {
		t.Fatal(err)
	}
	var exists bool
	if err := db.QueryRow("SELECT EXISTS(SELECT FROM pg_namespace WHERE nspname='phalanx')").Scan(&exists); err != nil || exists {
		t.Fatalf("rollback left partial schema: %v %v", exists, err)
	}
	initialize(t, db)
}

func seedExecution(t *testing.T, db *sql.DB) {
	t.Helper()
	exec(t, db, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)", []byte("r"), []byte("https://example.invalid/r"), []byte("same"))
	exec(t, db, "INSERT INTO phalanx.work_items(id,repository_id,request_json,created_at) VALUES ($1,$2,$3,$4)", []byte("i"), []byte("r"), []byte(`{"label":"x 😀"}`), []byte("same"))
	exec(t, db, `INSERT INTO phalanx.executions(id,item_id,version,state_json,created_at,updated_at,ready_since)
		VALUES ($1,$2,1,$3,$4,$4,9223372036854775807)`, []byte("e"), []byte("i"), []byte(`{"stage":"development","status":"queued","wait":null,"final_output":null}`), []byte("same"))
}

func TestJSONTextMigrationPreservesDataAndRejectsIncompatibleProjection(t *testing.T) {
	for _, nul := range []bool{false, true} {
		t.Run(fmt.Sprint("nul=", nul), func(t *testing.T) {
			db, _ := fixture(t)
			set, err := migrationSet()
			if err != nil {
				t.Fatal(err)
			}
			tx, err := db.Begin()
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback()
			for _, entry := range set[:3] {
				if _, err := tx.Exec(entry.sql); err != nil {
					t.Fatal(Diagnostic("initialize old schema", err))
				}
			}
			if _, err := tx.Exec(`CREATE TABLE phalanx.schema_migrations (
				version bigint PRIMARY KEY, name text NOT NULL, checksum text NOT NULL,
				applied_at timestamptz NOT NULL DEFAULT clock_timestamp())`); err != nil {
				t.Fatal(err)
			}
			for _, entry := range set[:3] {
				if _, err := tx.Exec("INSERT INTO phalanx.schema_migrations(version,name,checksum) VALUES($1,$2,$3)",
					entry.version, entry.name, entry.checksum); err != nil {
					t.Fatal(err)
				}
			}
			if err := tx.Commit(); err != nil {
				t.Fatal(err)
			}
			seedExecution(t, db)
			request := "{ \"label\" : \"two words\", \"n\" : 1.000e+04 }\n"
			if nul {
				request = `{"label":"before\u0000after"}`
			}
			exec(t, db, "UPDATE phalanx.work_items SET request_json=$1", []byte(request))
			// Closed history and an open execution must survive temporary expressions.
			exec(t, db, `INSERT INTO phalanx.executions(id,item_id,version,state_json,created_at,updated_at)
				VALUES (phalanx.bytes('old'),phalanx.bytes('i'),1,
				phalanx.bytes('{"stage":"delivery","status":"completed","final_output":{}}'),
				phalanx.bytes('old'),phalanx.bytes('old'))`)
			var token []byte
			if err := db.QueryRow("SELECT token FROM phalanx.operator_change").Scan(&token); err != nil {
				t.Fatal(err)
			}
			result, err := Admin(context.Background(), db, "migrate")
			if nul {
				if err == nil {
					t.Fatal("incompatible NUL projection silently migrated")
				}
				var version int
				if err := db.QueryRow("SELECT max(version) FROM phalanx.schema_migrations").Scan(&version); err != nil || version != 3 {
					t.Fatal("failed migration did not roll back", version, err)
				}
				return
			}
			if err != nil || !result.Compatible {
				t.Fatal("JSON text migration failed", result, err)
			}
			var got, after, label []byte
			if err := db.QueryRow("SELECT request_json,label FROM phalanx.work_items").Scan(&got, &label); err != nil ||
				string(got) != request || string(label) != "two words" {
				t.Fatal("migration changed payload or projection", string(got), string(label), err)
			}
			if err := db.QueryRow("SELECT token FROM phalanx.operator_change").Scan(&after); err != nil || !bytes.Equal(token, after) {
				t.Fatal("migration changed operator token", err)
			}
			var remaining int
			if err := db.QueryRow(`SELECT count(*) FROM pg_proc WHERE pronamespace='phalanx'::regnamespace
				AND proname IN ('json_bytes','json_raw','json_token_end','json_string_bytes','ascii_lower')`).Scan(&remaining); err != nil || remaining != 0 {
				t.Fatal("custom parser functions remain", remaining, err)
			}
		})
	}
}

func TestPostgresLosslessAndProjections(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	seedExecution(t, db)
	payload := []byte("{ \"literal\":\"\\\\u0000\", \"unicode\":\"😀é\", \"n\":1.000e+04, \"null\": null }\n")
	digest := []byte("historical-canonical-digest")
	exec(t, db, "INSERT INTO phalanx.request_receipts(scope,idempotency_key,request_digest,response_json) VALUES ($1,$2,$3,$4)",
		[]byte("captain-removal"), []byte("key\x00😀"), digest, payload)
	var got, gotDigest, label []byte
	if err := db.QueryRow("SELECT response_json,request_digest FROM phalanx.request_receipts").Scan(&got, &gotDigest); err != nil ||
		!bytes.Equal(got, payload) || !bytes.Equal(gotDigest, digest) {
		t.Fatalf("receipt changed: %q %v", got, err)
	}
	if err := db.QueryRow("SELECT label FROM phalanx.work_items").Scan(&label); err != nil || string(label) != "x 😀" {
		t.Fatalf("Unicode label changed: %q %v", label, err)
	}
	for _, entry := range []struct{ input, want string }{
		{`"\ud83d\ude00"`, "😀"}, {`"a\n\t\\\"/"`, "a\n\t\\\"/"},
		{`"é"`, "é"}, {`null`, ""}, {`1.000e+04`, "1.000e+04"},
	} {
		var value []byte
		if err := db.QueryRow("SELECT phalanx.json_compact($1::json)", entry.input).Scan(&value); err != nil || string(value) != entry.want {
			t.Fatalf("lossless scalar %s: got %q; error %v", entry.input, value, Diagnostic("decode", err))
		}
	}
	for _, entry := range []struct{ input, path, want string }{
		{`{"label":"two words"}`, "label", "two words"},
		{`{"label":"first","label":"second"}`, "label", "second"},
		{`{"ignored":[{"value":"[},\""}],"label":[1,null,{"a":"b"}]}`, "label", `[1,null,{"a":"b"}]`},
		{`{"label": { "a" : 1, "b" : "\u0061", "space" : " x " }}`, "label", `{"a":1,"b":"\u0061","space":" x "}`},
		{`{"label":null}`, "label", ""},
		{`{}`, "label", ""},
		{`{"label":"\\u0000"}`, "label", `\u0000`},
	} {
		var value []byte
		if err := db.QueryRow("SELECT phalanx.json_compact($1::json -> $2::text)", entry.input, entry.path).Scan(&value); err != nil || string(value) != entry.want {
			t.Fatalf("lossless path: got %q want %q; error %v", value, entry.want, Diagnostic("decode", err))
		}
	}
	var tokenBefore, tokenAfter []byte
	if err := db.QueryRow("SELECT token FROM phalanx.operator_change").Scan(&tokenBefore); err != nil {
		t.Fatal(err)
	}
	exec(t, db, `UPDATE phalanx.executions SET state_json=$1, updated_at=$2 WHERE id=$3`,
		[]byte(`{"stage":"publication","status":"running","wait":{"reason":"x 😀"},"final_output":null}`), []byte("later"), []byte("e"))
	exec(t, db, `UPDATE phalanx.executions SET state_json=$1, updated_at=$2 WHERE id=$3`,
		[]byte(`{"stage":"publication","status":"running","wait": { "reason" : "x 😀" },"final_output":null}`), []byte("whitespace-only"), []byte("e"))
	var unchangedWait []byte
	if err := db.QueryRow("SELECT wait_since FROM phalanx.operator_progress").Scan(&unchangedWait); err != nil || string(unchangedWait) != "later" {
		t.Fatal("JSON whitespace advanced wait progress", Diagnostic("read progress", err))
	}
	exec(t, db, `UPDATE phalanx.executions SET state_json=$1, updated_at=$2 WHERE id=$3`,
		[]byte(`{"stage":"development","status":"queued","wait":null,"final_output":null}`), []byte("last"), []byte("e"))
	var rounds, ready int64
	var advanced, wait []byte
	if err := db.QueryRow("SELECT revision_round,last_advanced_at,wait_since FROM phalanx.operator_progress").Scan(&rounds, &advanced, &wait); err != nil ||
		rounds != 2 || string(advanced) != "last" || wait != nil {
		t.Fatalf("progress effects: %d %q %q %v", rounds, advanced, wait, err)
	}
	if err := db.QueryRow("SELECT ready_since FROM phalanx.executions").Scan(&ready); err != nil || ready != int64(9223372036854775807) {
		t.Fatal("int64 timestamp changed", err)
	}
	if err := db.QueryRow("SELECT token FROM phalanx.operator_change").Scan(&tokenAfter); err != nil || bytes.Equal(tokenBefore, tokenAfter) {
		t.Fatal("operator token not invalidated", err)
	}
	for _, entry := range []struct{ state, want string }{
		{`{"stage":"done","status":"completed","final_output":{"reference":null}}`, "report_stored"},
		{`{"stage":"done","status":"completed","final_output":{"merge_commit":"abc"}}`, "checked_in"},
		{`{"stage":"done","status":"completed","final_output":{"draft":true}}`, "draft_published"},
		{`{"stage":"done","status":"completed","final_output":{"draft":0.1e1}}`, "draft_published"},
		{`{"stage":"done","status":"completed","final_output":{"draft":1e999999}}`, "ready_for_check_in"},
		{`{"stage":"done","status":"completed","final_output":{}}`, "ready_for_check_in"},
		{`{"stage":"done","status":"failed","final_output":{}}`, "failed"},
	} {
		exec(t, db, "UPDATE phalanx.executions SET state_json=$1", []byte(entry.state))
		var outcome []byte
		if err := db.QueryRow("SELECT outcome FROM phalanx.executions").Scan(&outcome); err != nil || string(outcome) != entry.want {
			t.Fatalf("outcome want %s got %s: %v", entry.want, outcome, err)
		}
	}
	// Equal timestamp ordering must not depend on heap order.
	for _, id := range []string{"second", "first"} {
		exec(t, db, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$1,$2)", []byte(id), []byte("same"))
	}
	rows, err := db.Query("SELECT id FROM phalanx.repositories ORDER BY insertion_order")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	order := []string{}
	for rows.Next() {
		var id []byte
		if err := rows.Scan(&id); err != nil {
			t.Fatal(err)
		}
		order = append(order, string(id))
	}
	if strings.Join(order, ",") != "r,second,first" {
		t.Fatal("insertion order changed", order)
	}
}

func TestPostgresConstraints(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	seedExecution(t, db)
	for _, statement := range []string{
		`INSERT INTO phalanx.executions(id,item_id,version,state_json,created_at,updated_at)
			SELECT phalanx.bytes('second'),item_id,version,state_json,created_at,updated_at FROM phalanx.executions`,
		`UPDATE phalanx.executions SET state_json='{"stage":"done","status":"completed","final_output":null}'`,
		`UPDATE phalanx.executions SET state_json='{"stage":"done","status":"completed"}'`,
		`UPDATE phalanx.executions SET version=0`,
		`UPDATE phalanx.dispatch_settings SET max_writers=0`,
		`INSERT INTO phalanx.work_dependencies VALUES (phalanx.bytes('i'),phalanx.bytes('i'),phalanx.bytes('checked_in'))`,
		`INSERT INTO phalanx.attempts(id,execution_id,stage,started_at) VALUES (phalanx.bytes('a'),phalanx.bytes('missing'),phalanx.bytes('development'),phalanx.bytes('now'))`,
		`INSERT INTO phalanx.request_receipts(scope,idempotency_key,request_digest,response_json)
			VALUES (phalanx.bytes('s'),phalanx.bytes('k'),phalanx.bytes('d'),phalanx.bytes('invalid json'))`,
	} {
		if _, err := db.Exec(statement); err == nil {
			t.Fatalf("constraint accepted %s", statement)
		}
	}
	for _, id := range []string{"a", "b"} {
		_, err := db.Exec(`INSERT INTO phalanx.attempts(id,execution_id,stage,started_at) VALUES ($1,$2,$3,$4)`,
			[]byte(id), []byte("e"), []byte("development"), []byte("same"))
		if (id == "a") != (err == nil) {
			t.Fatalf("one open attempt: %v", err)
		}
	}
	exec(t, db, `INSERT INTO phalanx.captains(id,session_ref,charter_revision,state,created_at,heartbeat_at)
			VALUES ($1,$1,$1,$2,$3,$3)`, []byte("c"), []byte("active"), []byte("same"))
	for _, id := range []string{"w1", "w2"} {
		_, err := db.Exec(`INSERT INTO phalanx.writers(id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at)
				VALUES ($1,$2,$3,$4,$5,$1,$1,$6,$7)`, []byte(id), []byte("e"), []byte("i"), []byte("c"),
			[]byte("test"), []byte("launching"), []byte("same"))
		if (id == "w1") != (err == nil) {
			t.Fatalf("one open writer: %v", Diagnostic("insert", err))
		}
	}
	for _, id := range []string{"s1", "s2"} {
		_, err := db.Exec(`INSERT INTO phalanx.issue_scout_passes(id,revision,state,repository_index,page,started_at)
				VALUES ($1,1,$2,0,1,$3)`, []byte(id), []byte("running"), []byte("same"))
		if (id == "s1") != (err == nil) {
			t.Fatalf("one active scout: %v", Diagnostic("insert", err))
		}
	}
	for _, value := range []string{"", " ", "\x00not-visible-to-sqlite-length", "nul\x00inside", "😀"} {
		_, source := testdb.New(t)
		var want, got bool
		if err := source.QueryRow("SELECT length(trim(?)) > 0", value).Scan(&want); err != nil {
			t.Fatal(err)
		}
		if err := db.QueryRow("SELECT phalanx.nonblank($1)", []byte(value)).Scan(&got); err != nil || want != got {
			t.Fatalf("source nonblank check differs: %v/%v %v", want, got, err)
		}
	}
}

func TestPostgresObservationProjection(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	seedExecution(t, db)
	for _, key := range []string{"b", "a"} {
		exec(t, db, `INSERT INTO phalanx.github_observations
			(execution_id,pr_url,head_sha,digest,version,observed_at,last_observed_at,observation_json)
			VALUES ($1,$2,$3,$4,1,$5,$5,$6)`, []byte("e"), []byte(key), []byte("head"), []byte("digest"),
			[]byte("same"), []byte(`{"pr":{"url":"`+key+`","number":42,"draft":false,"head_sha":"h"},"checks":{"status":"ok"},"duplicate_count":0}`))
	}
	var got []byte
	if err := db.QueryRow("SELECT url FROM phalanx.operator_pr").Scan(&got); err != nil || string(got) != "a" {
		t.Fatalf("WITHOUT ROWID key tie-break changed: %q %v", got, err)
	}
	exec(t, db, "UPDATE phalanx.github_observations SET last_observed_at=$1 WHERE pr_url=$2", []byte("z"), []byte("b"))
	if err := db.QueryRow("SELECT url FROM phalanx.operator_pr").Scan(&got); err != nil || string(got) != "b" {
		t.Fatalf("projection update lost: %q %v", got, err)
	}
}

func TestPostgresFlagHistoryParity(t *testing.T) {
	if bin := os.Getenv("PHALANX_FLAG_PROFILE_PG_BIN"); bin != "" {
		cluster := pgtest.StartCluster(t, bin, "flag_parity", 8, "", nil)
		t.Setenv("PHALANX_TEST_POSTGRES_DSN", cluster.URL("flag_parity", cluster.Password).String())
	}
	db, dsn := fixture(t)
	initialize(t, db)
	ctx := context.Background()
	pg, err := Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	defer pg.Close()
	path := filepath.Join(t.TempDir(), "flag-parity.sqlite3")
	if err := sqlite.Initialize(path); err != nil {
		t.Fatal(err)
	}
	local, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer local.Close()

	closeTime := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	stamp := closeTime.Format(time.RFC3339)
	observationTime := closeTime.Add(24*time.Hour - 15*time.Minute).Format(time.RFC3339)
	const completed = `{"stage":"delivery","status":"completed","publication_mode":"ready","target":"checked_in","final_output":{"merge_commit":"abc"}}`
	const running = `{"stage":"delivery","status":"running","publication_mode":"ready","target":"checked_in","final_output":null}`
	const deploy = `{"deployment":{"check_name":"deploy","commit":"abc","state":"%s"}}`
	seed := func(tx storage.Tx) error {
		if err := tx.Register("repo", "https://example.invalid/repo", stamp); err != nil {
			return err
		}
		for _, fixture := range []struct {
			id, state string
			payloads  []string
		}{
			{"success", completed, []string{fmt.Sprintf(deploy, "deployed"), fmt.Sprintf(deploy, "failed"), fmt.Sprintf(deploy, "pending"), `{}`}},
			{"pending", completed, []string{fmt.Sprintf(deploy, "pending")}},
			{"failed", completed, []string{fmt.Sprintf(deploy, "failed")}},
			{"active", running, []string{`{}`}},
		} {
			id := fixture.id
			if err := tx.InsertItem(storage.Item{ID: id, RepositoryID: "repo", Request: `{}`, CreatedAt: stamp}); err != nil {
				return err
			}
			if err := tx.InsertExecution(id, id, fixture.state, `{}`, stamp, "repo", 0, 0, nil); err != nil {
				return err
			}
			for i, payload := range fixture.payloads {
				key := fmt.Sprint(i)
				at := observationTime
				if id == "success" {
					beforeCloseDeadline := []time.Duration{15 * time.Minute, 15 * time.Minute, time.Hour, time.Minute}
					at = closeTime.Add(24*time.Hour - beforeCloseDeadline[i]).Format(time.RFC3339)
				}
				if _, err := tx.RecordObservation(id, "https://example.invalid/pr/"+key, "abc", key, 1, at, payload); err != nil {
					return err
				}
			}
		}
		for i, archive := range []struct{ id, outcome string }{
			{"archive", "archived"}, {"blocked\x00id", "blocked"}, {"refused", "refused"}, {"other", "archived"},
		} {
			at := closeTime.Add(time.Duration(i) * time.Second).Format(time.RFC3339)
			if err := tx.RecordArchive(archive.id, archive.outcome, "fixture", "captain", at); err != nil {
				return err
			}
		}
		return nil
	}
	for _, store := range []storage.Store{pg, local} {
		if err := store.Write(ctx, seed); err != nil {
			t.Fatal(err)
		}
		if err := store.Read(ctx, func(tx storage.Tx) error {
			ids := make([]string, 500, 504)
			for i := range ids {
				ids[i] = fmt.Sprintf("absent-%d", i)
			}
			got, err := tx.ArchivedSessions(append(ids, "archive", "blocked\x00id", "refused", "absent"))
			if err != nil {
				return err
			}
			want := map[string]bool{"archive": true, "blocked\x00id": true, "refused": true}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("archive lookup = %v, want %v", got, want)
			}
			rows, err := tx.ObservationProjections("success")
			if err != nil {
				return err
			}
			if len(rows) != 1 || string(rows[0].ObservationJSON) != fmt.Sprintf(deploy, "deployed") {
				t.Fatalf("scoped projection chose the wrong latest deployment: %+v", rows)
			}
			check, branch := "deploy", "main"
			for cutoff, want := range map[string][]string{
				closeTime.Add(-time.Hour).Format(time.RFC3339): {"success", "pending", "failed"},
				// Only a recorded failure stays a candidate past the window.
				closeTime.Add(time.Hour).Format(time.RFC3339): {"failed"},
			} {
				page, err := tx.OperatorClosedPage(nil, nil, 10, storage.OperatorFilter{
					ClosedAfter: &cutoff, DeploymentCheck: &check, DeploymentBranch: &branch})
				if err != nil {
					return err
				}
				ids := []string{}
				for _, row := range page {
					ids = append(ids, row.ID)
				}
				if !reflect.DeepEqual(ids, want) {
					t.Fatalf("%T deployment candidates after %s = %v, want %v", store, cutoff, ids, want)
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	for _, offset := range []time.Duration{-time.Microsecond, 0} {
		now := closeTime.Add(24*time.Hour + offset)
		read := func(store storage.Store) ([]application.FlagView, any) {
			app := application.New(store)
			app.Clock = func() time.Time { return now }
			raw, err := app.Flags(ctx)
			if err != nil {
				t.Fatal(err)
			}
			body := raw.(map[string]any)
			return body["flags"].([]application.FlagView), body["subjects"]
		}
		got, gotSubjects := read(pg)
		want, wantSubjects := read(local)
		if !reflect.DeepEqual(gotSubjects, wantSubjects) {
			t.Fatalf("flag subjects at %v differ:\nPostgres: %+v\nSQLite: %+v", now, gotSubjects, wantSubjects)
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("flags at %v differ:\nPostgres: %+v\nSQLite: %+v", now, got, want)
		}
		kinds := map[string]string{}
		for _, flag := range got {
			if flag.ExecutionID != "" && (strings.HasPrefix(flag.Kind, "deployment_") || flag.Kind == "deployed" || flag.Kind == "observation_stale") {
				kinds[flag.ExecutionID] = flag.Kind
			}
		}
		expected := map[string]string{"failed": "deployment_failed"}
		if offset < 0 {
			expected["success"], expected["pending"] = "deployed", "deployment_pending"
		} else {
			expected["active"], expected["pending"] = "observation_stale", "deployment_missing"
		}
		if !reflect.DeepEqual(kinds, expected) {
			t.Fatalf("execution flags at %v = %v, want %v", now, kinds, expected)
		}
	}
	for _, store := range []storage.Store{pg, local} {
		if err := store.Write(ctx, func(tx storage.Tx) error {
			_, err := tx.RecordObservation("active", "https://example.invalid/pr/bad", "abc", "bad", 1, "invalid-time", `{}`)
			return err
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := application.New(store).Flags(ctx); err == nil || !strings.Contains(err.Error(), "invalid-time") {
			t.Fatalf("invalid latest observation timestamp was not surfaced by %T: %v", store, err)
		}
	}
}

func TestPostgresLargeIndexedStringsAndCollisions(t *testing.T) {
	db, _ := fixture(t)
	initialize(t, db)
	// Deliberately force digest collisions before inserting any indexed values.
	exec(t, db, `CREATE OR REPLACE FUNCTION phalanx.uniqueness_digest(bytea) RETURNS bytea
		LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE RETURN decode(repeat('00',32),'hex')`)
	seedExecution(t, db)
	random := make([]byte, 8000)
	if _, err := rand.Read(random); err != nil {
		t.Fatal(err)
	}
	large := hex.EncodeToString(random)
	other := "z" + large[1:]
	for _, entry := range []struct{ id, remote string }{{"long1", large}, {"long2", other}} {
		exec(t, db, `INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)`,
			[]byte(entry.id), []byte(entry.remote), []byte("same"))
	}
	var actual []byte
	if err := db.QueryRow("SELECT remote FROM phalanx.repositories WHERE id=$1", []byte("long1")).Scan(&actual); err != nil || string(actual) != large {
		t.Fatal("large remote was truncated or rejected", Diagnostic("read", err))
	}
	isState := func(err error, states ...string) bool {
		var pgerr *pgconn.PgError
		if !errors.As(err, &pgerr) {
			return false
		}
		for _, state := range states {
			if pgerr.Code == state {
				return true
			}
		}
		return false
	}
	if _, err := db.Exec(`INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)`,
		[]byte("duplicate"), []byte(large), []byte("same")); !isState(err, "23505") {
		t.Fatal("duplicate long remote accepted", Diagnostic("insert", err))
	}
	if _, err := db.Exec(`UPDATE phalanx.repositories SET remote=$1 WHERE id=$2`,
		[]byte(large), []byte("long2")); !isState(err, "23505") {
		t.Fatal("duplicate long remote update accepted", Diagnostic("update", err))
	}
	longURL := "https://github.com/" + large + "/repo/pull/1"
	insertObservation := `INSERT INTO phalanx.github_observations
		(execution_id,pr_url,head_sha,digest,version,observed_at,last_observed_at,observation_json)
		VALUES ($1,$2,$3,$4,1,$5,$5,$6)`
	for _, digest := range []string{"d1", "d2"} {
		exec(t, db, insertObservation, []byte("e"), []byte(longURL), []byte("head"), []byte(digest), []byte("same"),
			[]byte(`{"pr":{"url":"`+longURL+`"}}`))
	}
	if _, err := db.Exec(insertObservation, []byte("e"), []byte(longURL), []byte("head"), []byte("d1"), []byte("same"),
		[]byte(`{}`)); !isState(err, "23505") {
		t.Fatal("duplicate long observation key accepted", Diagnostic("insert", err))
	}
	start := make(chan struct{})
	results := make(chan error, 2)
	for _, id := range []string{"race1", "race2"} {
		go func(id string) {
			<-start
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			_, err := db.ExecContext(ctx, `INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)`,
				[]byte(id), []byte("race"+large), []byte("same"))
			results <- err
		}(id)
	}
	close(start)
	success, conflict := 0, 0
	for range 2 {
		err := <-results
		if err == nil {
			success++
		} else if isState(err, "23505") {
			conflict++
		} else {
			t.Fatal(Diagnostic("race uniqueness", err))
		}
	}
	if success != 1 || conflict != 1 {
		t.Fatalf("uniqueness race produced successes=%d conflicts=%d", success, conflict)
	}
	first, err := db.BeginTx(context.Background(), &sql.TxOptions{Isolation: sql.LevelRepeatableRead})
	if err != nil {
		t.Fatal(err)
	}
	defer first.Rollback()
	stale, err := db.BeginTx(context.Background(), &sql.TxOptions{Isolation: sql.LevelRepeatableRead})
	if err != nil {
		t.Fatal(err)
	}
	defer stale.Rollback()
	for _, tx := range []*sql.Tx{first, stale} {
		if _, err := tx.Exec("SELECT count(*) FROM phalanx.repositories"); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := first.Exec(`INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)`,
		[]byte("rr1"), []byte("repeatable"+large), []byte("same")); err != nil {
		t.Fatal(Diagnostic("first repeatable-read writer", err))
	}
	if err := first.Commit(); err != nil {
		t.Fatal(err)
	}
	if _, err := stale.Exec(`INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)`,
		[]byte("rr2"), []byte("repeatable"+large), []byte("same")); !isState(err, "40001", "23505") {
		t.Fatal("stale snapshot bypassed exact uniqueness", Diagnostic("stale write", err))
	}
}

func TestPostgresRoles(t *testing.T) {
	db, dsn := fixture(t)
	suffix := fmt.Sprintf("%d", time.Now().UnixNano())
	owner, runtime := "pg02_owner_"+suffix, "pg02_runtime_"+suffix
	password := make([]byte, 24)
	if _, err := rand.Read(password); err != nil {
		t.Fatal(err)
	}
	secret := hex.EncodeToString(password)
	var original, database string
	if err := db.QueryRow("SELECT current_user,current_database()").Scan(&original, &database); err != nil {
		t.Fatal(err)
	}
	for _, role := range []string{owner, runtime} {
		exec(t, db, `CREATE ROLE "`+role+`" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '`+secret+`'`)
	}
	exec(t, db, `ALTER DATABASE "`+database+`" OWNER TO "`+owner+`"`)
	t.Cleanup(func() {
		exec(t, db, "DROP SCHEMA IF EXISTS phalanx CASCADE")
		exec(t, db, `ALTER DATABASE "`+database+`" OWNER TO "`+original+`"`)
		for _, role := range []string{owner, runtime} {
			exec(t, db, `DROP OWNED BY "`+role+`"`)
			exec(t, db, `DROP ROLE "`+role+`"`)
		}
	})
	openAs := func(role string) *sql.DB {
		t.Helper()
		uri, err := url.Parse(dsn)
		if err != nil {
			t.Fatal("invalid fixture URL")
		}
		uri.User = url.UserPassword(role, secret)
		connection, err := OpenAdmin(context.Background(), uri.String())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { connection.Close() })
		return connection
	}
	admin := openAs(owner)
	initialize(t, admin)
	for _, statement := range RuntimeGrants(runtime) {
		exec(t, admin, statement)
	}
	app := openAs(runtime)
	seedExecution(t, app)
	if _, err := Admin(context.Background(), app, "version"); err != nil {
		t.Fatal("runtime cannot check schema compatibility", err)
	}
	// A schema change that adds an object must leave the runtime able to use it.
	exec(t, admin, "CREATE TABLE phalanx.added_by_migration(id integer)")
	if _, err := Admin(context.Background(), admin, "migrate"); err == nil || !strings.Contains(err.Error(), "PHALANX_POSTGRES_RUNTIME_ROLE") {
		t.Fatal("migrate left the runtime without grants on a new table", err)
	}
	if _, err := Admin(context.Background(), admin, "migrate", owner); err == nil {
		t.Fatal("admin owner accepted as the runtime role")
	}
	if _, err := Admin(context.Background(), admin, "migrate", runtime); err != nil {
		t.Fatal(err)
	}
	if _, err := app.Exec("INSERT INTO phalanx.added_by_migration VALUES (1)"); err != nil {
		t.Fatal("runtime grants not reapplied", Diagnostic("runtime insert", err))
	}
	for _, statement := range []string{
		"CREATE TABLE phalanx.forbidden(id integer)", "DELETE FROM phalanx.schema_migrations", "DELETE FROM phalanx.import_receipt",
		"DELETE FROM phalanx.retained_execution_affinity", "DELETE FROM phalanx.retained_dispatch_aging",
		"ALTER TABLE phalanx.executions ADD COLUMN forbidden integer",
	} {
		if _, err := app.Exec(statement); err == nil {
			t.Fatal("runtime obtained DDL/ledger authority")
		}
	}
}

func TestMigrationNamesSorted(t *testing.T) {
	entries, err := migrations.ReadDir("migrations")
	if err != nil {
		t.Fatal(err)
	}
	set, err := migrationSet()
	if err != nil {
		t.Fatal(err)
	}
	names := []string{}
	for _, m := range set {
		names = append(names, strings.TrimPrefix(m.name, "migrations/"))
	}
	sort.Strings(names)
	if len(entries) != len(names) {
		t.Fatal("embedded migration missing from versioned ledger")
	}
	for i := range entries {
		if entries[i].Name() != names[i] {
			t.Fatal("embedded migration missing from versioned ledger")
		}
	}
}
