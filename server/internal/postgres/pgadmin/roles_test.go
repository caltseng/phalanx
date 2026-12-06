package pgadmin

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	osExec "os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/jackc/pgx/v5/pgconn"
)

func sqlState(err error) string {
	var failure *pgconn.PgError
	if errors.As(err, &failure) {
		return failure.Code
	}
	return ""
}

func randomSecret(t *testing.T) string {
	t.Helper()
	raw := make([]byte, 24)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	return hex.EncodeToString(raw)
}

func withUser(t *testing.T, dsn, role, secret string) string {
	t.Helper()
	uri, err := url.Parse(dsn)
	if err != nil {
		t.Fatal("invalid fixture URL")
	}
	uri.User = url.UserPassword(role, secret)
	return uri.String()
}

func control(t *testing.T, dsn string, statements ...string) {
	t.Helper()
	db, err := postgres.OpenAdmin(context.Background(), dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	for _, statement := range statements {
		exec(t, db, statement)
	}
}

// The documented read-only backup role: pg_read_all_data plus EXECUTE on the
// one helper that partial-index predicates fold at plan time.
func TestPostgresBackupRoleContract(t *testing.T) {
	ctx := context.Background()
	db, dsn := fixture(t)
	directory := os.Getenv("PHALANX_PG_BIN")
	if directory == "" {
		t.Fatal("PHALANX_PG_BIN required for disposable backup/restore acceptance")
	}
	initialize(t, db)
	seedExecution(t, db)
	backup := fmt.Sprintf("pg02_backup_%d", time.Now().UnixNano())
	secret := randomSecret(t)
	var database string
	if err := db.QueryRow("SELECT current_database()").Scan(&database); err != nil {
		t.Fatal(err)
	}
	exec(t, db, `REVOKE TEMPORARY ON DATABASE "`+database+`" FROM PUBLIC`)
	exec(t, db, `CREATE ROLE "`+backup+`" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '`+secret+`'`)
	t.Cleanup(func() { control(t, dsn, `DROP OWNED BY "`+backup+`"`, `DROP ROLE "`+backup+`"`) })
	if _, err := db.Exec(`GRANT pg_read_all_data TO "` + backup + `"`); err != nil {
		if os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") == "1" {
			t.Fatal(postgres.Diagnostic("grant pg_read_all_data (control needs ADMIN on it)", err))
		}
		t.Skip("test control role cannot grant pg_read_all_data")
	}
	readerDSN := withUser(t, dsn, backup, secret)
	reader, err := postgres.OpenAdmin(ctx, readerDSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	for _, query := range []string{
		"SELECT count(*) FROM phalanx.executions", "EXPLAIN SELECT count(*) FROM phalanx.session_archives",
	} {
		if _, err := reader.Exec(query); sqlState(err) != "42501" {
			t.Fatal("partial-index planning did not require phalanx.bytes EXECUTE", postgres.Diagnostic("probe", err))
		}
	}
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	if _, err := Backup(ctx, reader, readerDSN, filepath.Join(root, "refused"), directory, "test"); err == nil ||
		!strings.Contains(err.Error(), "GRANT EXECUTE ON FUNCTION phalanx.bytes(text)") {
		t.Fatal("backup without helper EXECUTE was not refused actionably", err)
	}
	control(t, dsn, `GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO "`+backup+`"`)

	tables, err := reader.Query("SELECT tablename FROM pg_tables WHERE schemaname='phalanx' ORDER BY 1")
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for tables.Next() {
		var name string
		if err := tables.Scan(&name); err != nil {
			t.Fatal(err)
		}
		names = append(names, name)
	}
	if err := tables.Close(); err != nil || len(names) < 30 {
		t.Fatal("cannot list phalanx tables", err)
	}
	for _, name := range names {
		var rows int64
		if err := reader.QueryRow(`SELECT count(*) FROM phalanx."` + name + `"`).Scan(&rows); err != nil {
			t.Fatal(postgres.Diagnostic("read "+name, err))
		}
	}
	var sequence string
	if err := reader.QueryRow("SELECT sequencename FROM pg_sequences WHERE schemaname='phalanx' ORDER BY 1 LIMIT 1").Scan(&sequence); err != nil {
		t.Fatal(err)
	}
	for _, statement := range []string{
		"INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ('x','https://example.invalid/x','t')",
		"UPDATE phalanx.executions SET version=version", "DELETE FROM phalanx.work_items",
		"TRUNCATE phalanx.request_receipts", "CREATE TABLE phalanx.forbidden(id integer)",
		"CREATE TEMPORARY TABLE forbidden(id integer)", "SELECT nextval('phalanx." + sequence + "')",
		"SELECT setval('phalanx." + sequence + "', 1)", "SELECT phalanx.json_document('{}'::text)",
		"SELECT phalanx.nonblank('x'::bytea)",
	} {
		if _, err := reader.Exec(statement); sqlState(err) != "42501" {
			t.Fatal("backup role obtained a denied capability", statement, postgres.Diagnostic("probe", err))
		}
	}
	for _, statement := range []string{
		"GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO PUBLIC",
		"GRANT SELECT ON ALL TABLES IN SCHEMA phalanx TO PUBLIC",
	} {
		_, _ = reader.Exec(statement) // Warning or error; verified through the ACLs below.
	}
	verifyACL := func(dsn string) {
		t.Helper()
		db, err := postgres.OpenAdmin(ctx, dsn)
		if err != nil {
			t.Fatal(err)
		}
		defer db.Close()
		var grantees, publicReads int
		var grantable bool
		if err := db.QueryRow(`SELECT count(*), bool_or(a.is_grantable)
			FROM pg_proc p, aclexplode(p.proacl) a
			WHERE p.oid='phalanx.bytes(text)'::regprocedure AND a.grantee IN ($1::regrole::oid, 0)`, backup).Scan(&grantees, &grantable); err != nil {
			t.Fatal(err)
		}
		if err := db.QueryRow(`SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a
			WHERE c.relnamespace='phalanx'::regnamespace AND a.grantee=0`).Scan(&publicReads); err != nil {
			t.Fatal(err)
		}
		if grantees != 1 || grantable || publicReads != 0 {
			t.Fatal("backup grant is not exactly one non-grantable helper EXECUTE", grantees, grantable, publicReads)
		}
	}
	verifyACL(dsn)
	saved, err := Backup(ctx, reader, readerDSN, filepath.Join(root, "backup"), directory, "test")
	if err != nil {
		t.Fatal("native backup as minimal backup role failed", err)
	}
	if err := reader.Close(); err != nil {
		t.Fatal(err)
	}

	// Restore recreates every helper: explicit grants are gone and must be reapplied.
	restored, restoredDSN := fixture(t)
	if _, err := Restore(ctx, restored, restoredDSN, filepath.Join(root, "backup"), directory); err != nil {
		t.Fatal(err)
	}
	var publicFunctions int
	if err := restored.QueryRow(`SELECT count(*) FROM pg_proc
		WHERE pronamespace='phalanx'::regnamespace AND has_function_privilege('public', oid, 'EXECUTE')`).Scan(&publicFunctions); err != nil {
		t.Fatal(err)
	}
	if publicFunctions != 0 {
		t.Fatal("restore left phalanx functions executable by PUBLIC", publicFunctions)
	}
	var helper, other bool
	if err := restored.QueryRow(`SELECT has_function_privilege($1, 'phalanx.bytes(text)', 'EXECUTE'),
		has_function_privilege($1, 'phalanx.json_document(text)', 'EXECUTE')`, backup).Scan(&helper, &other); err != nil {
		t.Fatal(err)
	}
	if helper || other {
		t.Fatal("restored helper unexpectedly kept backup role EXECUTE", helper, other)
	}
	exec(t, restored, `GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO "`+backup+`"`)
	if err := restored.Close(); err != nil {
		t.Fatal(err)
	}
	verifyACL(restoredDSN)
	restoredReaderDSN := withUser(t, restoredDSN, backup, secret)
	restoredReader, err := postgres.OpenAdmin(ctx, restoredReaderDSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { restoredReader.Close() })
	again, err := Backup(ctx, restoredReader, restoredReaderDSN, filepath.Join(root, "again"), directory, "test")
	if err != nil || !reflect.DeepEqual(saved.Tables, again.Tables) || !reflect.DeepEqual(saved.Sequences, again.Sequences) {
		t.Fatal("backup role did not regain verified backup after reapplied grant", err)
	}
}

type ownedCluster struct {
	user, secret string
	port         int
}

func (c ownedCluster) dsn(user, secret string) string {
	return (&url.URL{Scheme: "postgres", User: url.UserPassword(user, secret),
		Host: fmt.Sprintf("127.0.0.1:%d", c.port), Path: "/postgres", RawQuery: "sslmode=disable"}).String()
}

// pgTool runs a PostgreSQL client tool and returns redacted output.
func pgTool(t *testing.T, bin string, env []string, redact []string, name string, args ...string) (string, error) {
	t.Helper()
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	log := filepath.Join(t.TempDir(), "tool.log")
	file, err := os.OpenFile(log, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	cmd := osExec.CommandContext(ctx, filepath.Join(bin, name), args...)
	cmd.Env = env
	cmd.Stdout, cmd.Stderr = file, file
	runErr := cmd.Run()
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	output := string(raw)
	for _, secret := range redact {
		output = strings.ReplaceAll(output, secret, "[redacted]")
	}
	if strings.Contains(output, "SCRAM-SHA-256$") {
		output = "[output withheld: contains a password verifier]"
	}
	return output, runErr
}

func startOwnedCluster(t *testing.T, bin, user string) ownedCluster {
	t.Helper()
	root := t.TempDir()
	cluster := ownedCluster{user: user, secret: randomSecret(t)}
	data, pw := filepath.Join(root, "data"), filepath.Join(root, "password")
	if err := os.WriteFile(pw, []byte(cluster.secret), 0600); err != nil {
		t.Fatal(err)
	}
	env := append(os.Environ(), "PGPASSFILE="+os.DevNull)
	if output, err := pgTool(t, bin, env, []string{cluster.secret}, "initdb", "-D", data, "-U", user, "--pwfile", pw,
		"--auth-host=scram-sha-256", "--auth-local=scram-sha-256", "--encoding=UTF8", "--locale=C"); err != nil {
		t.Fatal("synthetic cluster initialization failed", err, output)
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cluster.port = listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	file, err := os.OpenFile(filepath.Join(data, "postgresql.conf"), os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	_, writeErr := fmt.Fprintf(file, "\nlisten_addresses='127.0.0.1'\nport=%d\nmax_connections=12\nunix_socket_directories=''\n", cluster.port)
	if err := errors.Join(writeErr, file.Close()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if output, err := pgTool(t, bin, env, nil, "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"); err != nil {
			t.Error("synthetic cluster stop failed", err, output)
		}
	})
	if output, err := pgTool(t, bin, env, nil, "pg_ctl", "-D", data, "-l", filepath.Join(root, "postgres.log"), "-w", "start"); err != nil {
		t.Fatal("synthetic cluster start failed", err, output)
	}
	return cluster
}

type roleShape struct {
	Super, Inherit, CreateRole, CreateDB, Login, Replication, BypassRLS bool
	ConnLimit                                                           int
	ValidUntil                                                          sql.NullTime
}

type membership struct {
	Role, Member, Grantor        string
	Admin, Inherit, SetSelection bool
}

func roleEvidence(t *testing.T, db *sql.DB, roles []string) (map[string]roleShape, []membership) {
	t.Helper()
	shapes := map[string]roleShape{}
	for _, role := range roles {
		var shape roleShape
		if err := db.QueryRow(`SELECT rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolreplication,
			rolbypassrls,rolconnlimit,rolvaliduntil FROM pg_roles WHERE rolname=$1`, role).Scan(
			&shape.Super, &shape.Inherit, &shape.CreateRole, &shape.CreateDB, &shape.Login,
			&shape.Replication, &shape.BypassRLS, &shape.ConnLimit, &shape.ValidUntil); err != nil {
			t.Fatal(postgres.Diagnostic("inspect restored role "+role, err))
		}
		shapes[role] = shape
	}
	rows, err := db.Query(`SELECT m.roleid::regrole::text, m.member::regrole::text, m.grantor::regrole::text,
		m.admin_option, m.inherit_option, m.set_option FROM pg_auth_members m
		WHERE m.member::regrole::text = ANY($1) ORDER BY 1, 2`, roles)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var members []membership
	for rows.Next() {
		var entry membership
		if err := rows.Scan(&entry.Role, &entry.Member, &entry.Grantor, &entry.Admin, &entry.Inherit, &entry.SetSelection); err != nil {
			t.Fatal(err)
		}
		members = append(members, entry)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	return shapes, members
}

func fileSHA256(t *testing.T, path string) string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// The documented PG17 globals procedure onto a cluster whose bootstrap
// superuser differs from the one that granted the archived memberships.
func TestPostgresGlobalsRestoreDifferentBootstrap(t *testing.T) {
	bin := os.Getenv("PHALANX_PG_BIN")
	if bin == "" || (os.Getenv("PHALANX_TEST_POSTGRES_DSN") == "" &&
		os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") != "1") {
		if os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") == "1" {
			t.Fatal("explicit disposable PostgreSQL tools required")
		}
		t.Skip("owned PostgreSQL acceptance cluster not selected")
	}
	ctx := context.Background()
	origin := startOwnedCluster(t, bin, "synth_origin_boot")
	destination := startOwnedCluster(t, bin, "synth_restore_boot")
	roles := []string{"synth_owner", "synth_backup"}
	passwords := map[string]string{"synth_owner": randomSecret(t), "synth_backup": randomSecret(t)}
	redact := []string{origin.secret, destination.secret, passwords["synth_owner"], passwords["synth_backup"]}
	source, err := postgres.OpenAdmin(ctx, origin.dsn(origin.user, origin.secret))
	if err != nil {
		t.Fatal(err)
	}
	defer source.Close()
	exec(t, source, `CREATE ROLE synth_owner LOGIN NOSUPERUSER CREATEDB NOCREATEROLE CONNECTION LIMIT 5 PASSWORD '`+passwords["synth_owner"]+`'`)
	exec(t, source, `CREATE ROLE synth_backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 3 VALID UNTIL '2099-01-01 00:00:00+00' PASSWORD '`+passwords["synth_backup"]+`'`)
	exec(t, source, "GRANT pg_read_all_data TO synth_backup")
	wantShapes, wantMembers := roleEvidence(t, source, roles)

	artifact := filepath.Join(t.TempDir(), "globals.sql")
	sourceEnv, err := toolEnvironment(origin.dsn(origin.user, origin.secret))
	if err != nil {
		t.Fatal(err)
	}
	if output, err := pgTool(t, bin, sourceEnv, redact, "pg_dumpall", "--globals-only", "--file="+artifact); err != nil {
		t.Fatal("synthetic globals backup failed", err, output)
	}
	if err := os.Chmod(artifact, 0400); err != nil {
		t.Fatal(err)
	}
	archived := fileSHA256(t, artifact)
	raw, err := os.ReadFile(artifact)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\n")
	grantedBy := "GRANT pg_read_all_data TO synth_backup WITH INHERIT TRUE GRANTED BY synth_origin_boot;"
	present := map[string]bool{}
	for _, line := range lines {
		present[line] = true
	}
	if !present[grantedBy] || !present["CREATE ROLE synth_origin_boot;"] {
		t.Fatal("pg_dumpall globals did not carry the origin grantor/bootstrap entries this procedure addresses")
	}

	destinationEnv, err := toolEnvironment(destination.dsn(destination.user, destination.secret))
	if err != nil {
		t.Fatal(err)
	}
	output, err := pgTool(t, bin, destinationEnv, redact, "psql", "-X", "-v", "ON_ERROR_STOP=1", "--single-transaction", "--file="+artifact)
	if err == nil || !strings.Contains(output, "ADMIN option on role \"pg_read_all_data\"") {
		t.Fatal("verbatim replay onto a different bootstrap did not fail at the archived grantor", err, output)
	}
	target, err := postgres.OpenAdmin(ctx, destination.dsn(destination.user, destination.secret))
	if err != nil {
		t.Fatal(err)
	}
	defer target.Close()
	var leftovers int
	if err := target.QueryRow("SELECT count(*) FROM pg_roles WHERE rolname LIKE 'synth\\_%' AND rolname<>$1", destination.user).Scan(&leftovers); err != nil || leftovers != 0 {
		t.Fatal("failed verbatim replay was not rolled back", err, leftovers)
	}

	// Reviewed adaptation: verbatim Phalanx role entries (never the origin
	// bootstrap) plus memberships reissued by the authorized restore admin.
	var adapted []string
	for _, role := range roles {
		var create, alter []string
		for _, line := range lines {
			if line == "CREATE ROLE "+role+";" {
				create = append(create, line)
			}
			if strings.HasPrefix(line, "ALTER ROLE "+role+" WITH ") {
				alter = append(alter, line)
			}
		}
		if len(create) != 1 || len(alter) != 1 {
			t.Fatal("globals artifact role entries are not exactly one CREATE/ALTER pair", role)
		}
		adapted = append(adapted, create[0], alter[0])
	}
	adapted = append(adapted, "GRANT pg_read_all_data TO synth_backup WITH INHERIT TRUE;")
	reviewed := filepath.Join(t.TempDir(), "phalanx-roles.sql")
	if err := os.WriteFile(reviewed, []byte(strings.Join(adapted, "\n")+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if output, err := pgTool(t, bin, destinationEnv, redact, "psql", "-X", "-v", "ON_ERROR_STOP=1", "--single-transaction", "--file="+reviewed); err != nil {
		t.Fatal("reviewed role restore failed", err, output)
	}

	gotShapes, gotMembers := roleEvidence(t, target, roles)
	if !reflect.DeepEqual(wantShapes, gotShapes) {
		t.Fatal("restored role attributes differ from the archived roles")
	}
	if len(wantMembers) != 1 || len(gotMembers) != 1 || wantMembers[0].Grantor != origin.user || gotMembers[0].Grantor != destination.user {
		t.Fatal("unexpected membership grantors", wantMembers, gotMembers)
	}
	wantMembers[0].Grantor = destination.user // the only intentional adaptation
	if !reflect.DeepEqual(wantMembers, gotMembers) {
		t.Fatal("restored membership options differ", wantMembers, gotMembers)
	}
	var originBootstrap bool
	if err := target.QueryRow("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname=$1)", origin.user).Scan(&originBootstrap); err != nil || originBootstrap {
		t.Fatal("procedure recreated the origin bootstrap superuser", err)
	}
	restored, err := postgres.OpenAdmin(ctx, destination.dsn("synth_backup", passwords["synth_backup"]))
	if err != nil {
		t.Fatal("restored role cannot log in with its archived password verifier", err)
	}
	defer restored.Close()
	var reads bool
	if err := restored.QueryRow("SELECT pg_has_role('pg_read_all_data', 'USAGE')").Scan(&reads); err != nil || !reads {
		t.Fatal("restored backup role lost pg_read_all_data", err)
	}
	if fileSHA256(t, artifact) != archived {
		t.Fatal("globals artifact changed during restore")
	}
}
