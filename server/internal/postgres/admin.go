// Package postgres owns PostgreSQL storage, transactions and explicit schema administration.
// Offline SQLite import and backup/restore live in package pgadmin.
package postgres

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"embed"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/stdlib"
)

// SchemaLockKey is PHLX followed by 00000001. Runtime takes its shared session
// counterpart on a pinned pool connection BEFORE beginning any transaction.
const SchemaLockKey int64 = 0x50484c5800000001

const SchemaVersion = 8

// AdditiveLedger marks a build whose runtime keeps serving a ledger extended by
// newer migrations that are recorded as additive. The deploy planner
// (scripts/cloud_run_deploy.py) reads this exact line from the serving commit.
const AdditiveLedger = true

//go:embed migrations/*.sql
var migrations embed.FS

type migration struct {
	version  int
	name     string
	sql      string
	checksum string
	additive bool
}

// migrationFiles lists every migration in version order. Declare a migration
// additive only when every earlier build's queries keep working after it: it may
// add tables, indexes, triggers and nullable or defaulted columns, and must not
// drop, rename, retype, constrain or rewrite anything an earlier build uses. A
// declaration is fixed once released. Keep one entry per line for the planner.
var migrationFiles = []struct {
	name     string
	additive bool
}{
	{"migrations/001_schema26.sql", false},
	{"migrations/002_query_helpers.sql", false},
	{"migrations/003_import_receipt.sql", false},
	{"migrations/004_json_text.sql", false},
	{"migrations/005_retained_sqlite26.sql", false},
	{"migrations/006_dispatch_pauses.sql", true},
	{"migrations/007_dispatch_pause_resume.sql", true},
	{"migrations/008_provider_quotas.sql", true},
}

func migrationSet() ([]migration, error) {
	var result []migration
	for index, file := range migrationFiles {
		body, err := migrations.ReadFile(file.name)
		if err != nil {
			return nil, errors.New("cannot read embedded PostgreSQL migration")
		}
		sum := sha256.Sum256(body)
		result = append(result, migration{index + 1, file.name, string(body), hex.EncodeToString(sum[:]), file.additive})
	}
	return result, nil
}

// Diagnostic deliberately omits server messages, SQL, addresses and arguments.
// PostgreSQL diagnostics can contain unrestricted user strings and credentials.
func Diagnostic(operation string, err error) error {
	if err == nil {
		return nil
	}
	var pgerr *pgconn.PgError
	if errors.As(err, &pgerr) {
		return fmt.Errorf("%s failed (PostgreSQL SQLSTATE %s)", operation, pgerr.Code)
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return fmt.Errorf("%s timed out", operation)
	}
	if errors.Is(err, context.Canceled) {
		return fmt.Errorf("%s cancelled", operation)
	}
	return fmt.Errorf("%s failed; verify connection, permissions and PostgreSQL availability", operation)
}

// OpenAdmin uses only the explicitly supplied DSN, never ambient PG* selection.
// Connection details must not be included in callers' diagnostics.
func OpenAdmin(ctx context.Context, dsn string) (*sql.DB, error) {
	config, err := ConnectionConfig(dsn)
	if err != nil {
		return nil, err
	}
	db := stdlib.OpenDB(*config)
	db.SetMaxOpenConns(2)
	db.SetMaxIdleConns(2)
	if err := db.PingContext(ctx); err != nil {
		_ = db.Close()
		return nil, Diagnostic("connect PostgreSQL", err)
	}
	return db, nil
}

func ConnectionConfig(dsn string) (*pgx.ConnConfig, error) {
	if dsn == "" {
		return nil, errors.New("PHALANX_POSTGRES_DSN must be explicitly configured")
	}
	if _, present := os.LookupEnv("PGSERVICE"); present {
		return nil, errors.New("unset ambient PGSERVICE; PostgreSQL administration requires an explicit connection URL")
	}
	uri, err := url.Parse(dsn)
	if err != nil || (uri.Scheme != "postgres" && uri.Scheme != "postgresql") || uri.User == nil ||
		uri.User.Username() == "" || strings.TrimPrefix(uri.Path, "/") == "" {
		return nil, errors.New("PostgreSQL requires an explicit URL with user, database, host and sslmode")
	}
	query := uri.Query()
	host := uri.Hostname()
	if host != "" && query.Has("host") && query.Get("host") != host {
		return nil, errors.New("PostgreSQL URL contains conflicting hosts")
	}
	if host == "" {
		host = query.Get("host")
	}
	if host == "" || strings.Contains(host, ",") || query.Has("service") || query.Has("servicefile") ||
		query.Has("user") || query.Has("dbname") || query.Has("database") || query.Has("password") || query.Has("passfile") {
		return nil, errors.New("PostgreSQL URL requires one explicit host and no service or identity overrides")
	}
	mode := query.Get("sslmode")
	local := strings.HasPrefix(host, "/") || host == "localhost"
	if ip := net.ParseIP(host); ip != nil {
		local = ip.IsLoopback()
	}
	if mode != "verify-full" && !(mode == "disable" && local) {
		return nil, errors.New("PostgreSQL requires sslmode=verify-full, or explicit sslmode=disable on loopback or Unix sockets")
	}
	// Override all ambient connection identity and runtime parameters.
	query.Set("host", host)
	password, _ := uri.User.Password()
	query.Set("password", password)
	query.Set("passfile", "")
	query.Set("connect_timeout", "4")
	for _, key := range []string{"sslcert", "sslkey", "sslrootcert", "sslpassword"} {
		if !query.Has(key) {
			query.Set(key, "")
		}
	}
	query.Set("target_session_attrs", "any")
	if uri.Port() != "" {
		query.Set("port", uri.Port())
	} else if !query.Has("port") {
		query.Set("port", "5432")
	}
	uri.RawQuery = query.Encode()
	config, err := pgx.ParseConfig(uri.String())
	if err != nil {
		return nil, Diagnostic("parse PostgreSQL connection configuration", err)
	}
	config.Password, _ = uri.User.Password()
	config.RuntimeParams = map[string]string{
		"search_path": "pg_catalog,phalanx", "application_name": "phalanx-schema-admin",
	}
	config.ValidateConnect = nil
	config.ConnectTimeout = 4 * time.Second
	return config, nil
}

// Version contains no connection identity, SQL or installation data.
type Version struct {
	Backend    string `json:"backend"`
	Version    int    `json:"version"`
	Compatible bool   `json:"compatible"`
	// Ahead counts newer additive versions this binary serves but did not apply.
	Ahead int `json:"additive_ahead"`
	// SQLite is set by the admin command; the runtime store does not link SQLite.
	SQLite int `json:"logical_sqlite_schema"`
}

const RevokePublic = "REVOKE ALL ON SCHEMA phalanx FROM PUBLIC; REVOKE ALL ON ALL FUNCTIONS IN SCHEMA phalanx FROM PUBLIC"

func LockSchema(ctx context.Context, tx *sql.Tx, exclusive bool) error {
	query := "SELECT pg_try_advisory_xact_lock_shared($1)"
	if exclusive {
		query = "SELECT pg_try_advisory_xact_lock($1)"
	}
	var acquired bool
	if err := tx.QueryRowContext(ctx, query, SchemaLockKey).Scan(&acquired); err != nil {
		return Diagnostic("acquire PostgreSQL schema lock", err)
	}
	if !acquired {
		return errors.New("PostgreSQL schema is in use; retry explicit administration after active operations finish")
	}
	return nil
}

type Queryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func CheckServer(ctx context.Context, tx Queryer) error {
	var version int
	if err := tx.QueryRowContext(ctx, "SHOW server_version_num").Scan(&version); err != nil {
		return Diagnostic("inspect PostgreSQL server version", err)
	}
	if version < 170000 || version >= 180000 {
		return errors.New("PostgreSQL 17 is required")
	}
	var encoding string
	if err := tx.QueryRowContext(ctx, "SHOW server_encoding").Scan(&encoding); err != nil {
		return Diagnostic("inspect PostgreSQL encoding", err)
	}
	if encoding != "UTF8" {
		return errors.New("PostgreSQL database encoding must be UTF8")
	}
	return nil
}

func inspect(ctx context.Context, tx Queryer, set []migration) (Version, error) {
	result := Version{Backend: "postgres"}
	// One round trip reads the recovery fence beside the ledger; a missing
	// ledger fails with undefined_table and an empty one is refused below.
	// to_jsonb reads the additive flag without failing on ledgers that predate it.
	rows, err := tx.QueryContext(ctx, `SELECT to_regclass('public.phalanx_restore_fence') IS NOT NULL, version, name, checksum,
		COALESCE((to_jsonb(m)->>'additive')::boolean, false)
		FROM phalanx.schema_migrations m ORDER BY version`)
	if err != nil {
		var pgerr *pgconn.PgError
		if errors.As(err, &pgerr) && pgerr.Code == "42P01" {
			return result, errors.New("PostgreSQL schema is uninitialized or partial; explicit initialize requires an empty database")
		}
		return result, Diagnostic("read PostgreSQL migration ledger", err)
	}
	defer rows.Close()
	index := 0
	for rows.Next() {
		var fenced, additive bool
		var version int
		var name, checksum string
		if err := rows.Scan(&fenced, &version, &name, &checksum, &additive); err != nil {
			return result, Diagnostic("decode PostgreSQL migration ledger", err)
		}
		if fenced {
			return result, errors.New("PostgreSQL restore is incomplete or unverified; runtime fenced; restore again into a new empty database")
		}
		if version != index+1 || (index >= len(set) && !additive) {
			return result, errors.New("PostgreSQL migration ledger contains an unknown version or a gap")
		}
		if index < len(set) && (name != set[index].name || checksum != set[index].checksum) {
			return result, errors.New("PostgreSQL migration checksum drift; restore the matching binary or investigate offline")
		}
		result.Version = version
		index++
	}
	if err := rows.Err(); err != nil {
		return result, Diagnostic("read PostgreSQL migration ledger", err)
	}
	if index == 0 {
		return result, errors.New("PostgreSQL migration ledger is partial")
	}
	// Newer versions recorded as additive keep this build's queries valid.
	result.Compatible = index >= len(set)
	result.Ahead = index - min(index, len(set))
	return result, nil
}

// Admin runs exactly one explicit, transactional schema operation. No caller
// from HTTP startup, health or ordinary clients invokes this function.
// runtimeRoles, if any, receive the documented runtime grants after initialize or migrate.
func Admin(ctx context.Context, db *sql.DB, command string, runtimeRoles ...string) (result Version, returned error) {
	if command != "initialize" && command != "migrate" && command != "version" {
		return result, errors.New("expected initialize, migrate or version")
	}
	tx, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelReadCommitted})
	if err != nil {
		return result, Diagnostic("begin PostgreSQL administration", err)
	}
	defer func() {
		if err := tx.Rollback(); err != nil && !errors.Is(err, sql.ErrTxDone) {
			returned = errors.Join(returned, Diagnostic("rollback PostgreSQL administration", err))
		}
	}()
	result, err = Administer(ctx, tx, command, runtimeRoles...)
	if err != nil {
		return result, err
	}
	if err := tx.Commit(); err != nil {
		return result, errors.New("PostgreSQL administration COMMIT outcome unknown; inspect version with the same binary before retrying")
	}
	return result, nil
}

func Administer(ctx context.Context, tx *sql.Tx, command string, runtimeRoles ...string) (result Version, returned error) {
	set, err := migrationSet()
	if err != nil {
		return result, err
	}
	if err := LockSchema(ctx, tx, command != "version"); err != nil {
		return result, err
	}
	if err := CheckServer(ctx, tx); err != nil {
		return result, err
	}
	if _, err := tx.ExecContext(ctx, "SET LOCAL lock_timeout = '2s'"); err != nil {
		return result, Diagnostic("set PostgreSQL administration timeout", err)
	}
	if command == "initialize" {
		if err := RequireEmpty(ctx, tx); err != nil {
			return result, err
		}
		if _, err := tx.ExecContext(ctx, set[0].sql); err != nil {
			return result, Diagnostic("initialize PostgreSQL schema", err)
		}
		if _, err := tx.ExecContext(ctx, `CREATE TABLE phalanx.schema_migrations (
			version bigint PRIMARY KEY CHECK (version > 0),
			name text NOT NULL, checksum text NOT NULL CHECK (length(checksum) = 64),
			applied_at timestamptz NOT NULL DEFAULT clock_timestamp())`); err != nil {
			return result, Diagnostic("create PostgreSQL migration ledger", err)
		}
		if _, err := tx.ExecContext(ctx,
			"INSERT INTO phalanx.schema_migrations(version,name,checksum) VALUES ($1,$2,$3)",
			set[0].version, set[0].name, set[0].checksum); err != nil {
			return result, Diagnostic("record PostgreSQL migration", err)
		}
		// Newly created functions are not callable by unrelated database roles.
		if _, err := tx.ExecContext(ctx, RevokePublic); err != nil {
			return result, Diagnostic("restrict PostgreSQL schema access", err)
		}
	}
	result, err = inspect(ctx, tx, set)
	if err != nil {
		return result, err
	}
	if command == "migrate" || command == "initialize" {
		// Record each version's additive declaration so earlier builds can keep serving.
		if _, err := tx.ExecContext(ctx, "ALTER TABLE phalanx.schema_migrations ADD COLUMN IF NOT EXISTS additive boolean NOT NULL DEFAULT false"); err != nil {
			return result, Diagnostic("extend PostgreSQL migration ledger", err)
		}
		for _, known := range set {
			if known.version > result.Version {
				break
			}
			if _, err := tx.ExecContext(ctx, "UPDATE phalanx.schema_migrations SET additive=$2 WHERE version=$1 AND additive<>$2",
				known.version, known.additive); err != nil {
				return result, Diagnostic("record PostgreSQL migration compatibility", err)
			}
		}
		for _, next := range set {
			if next.version <= result.Version {
				continue
			}
			if _, err := tx.ExecContext(ctx, next.sql); err != nil {
				return result, Diagnostic("apply PostgreSQL migration", err)
			}
			if _, err := tx.ExecContext(ctx, "INSERT INTO phalanx.schema_migrations(version,name,checksum,additive) VALUES ($1,$2,$3,$4)",
				next.version, next.name, next.checksum, next.additive); err != nil {
				return result, Diagnostic("record PostgreSQL migration", err)
			}
		}
		result, err = inspect(ctx, tx, set)
		if err != nil {
			return result, err
		}
		for _, role := range runtimeRoles {
			if err := grantRuntime(ctx, tx, role); err != nil {
				return result, err
			}
		}
		if err := requireRuntimeGrants(ctx, tx); err != nil {
			return result, err
		}
	}
	return result, nil
}

// runtimeReadOnly are the tables the runtime role may read but never write.
var runtimeReadOnly = []string{"schema_migrations", "import_receipt", "retained_execution_affinity", "retained_dispatch_aging"}

// RuntimeGrants returns the documented least-privilege grants for a runtime role.
func RuntimeGrants(role string) []string {
	quoted := pgx.Identifier{role}.Sanitize()
	readOnly := []string{}
	for _, table := range runtimeReadOnly {
		readOnly = append(readOnly, "phalanx."+table)
	}
	return []string{
		"GRANT USAGE ON SCHEMA phalanx TO " + quoted,
		"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA phalanx TO " + quoted,
		"REVOKE INSERT, UPDATE, DELETE ON " + strings.Join(readOnly, ", ") + " FROM " + quoted,
		"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA phalanx TO " + quoted,
		"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA phalanx TO " + quoted,
	}
}

func grantRuntime(ctx context.Context, tx *sql.Tx, role string) error {
	var separate bool
	if err := tx.QueryRowContext(ctx, `SELECT NOT r.rolsuper AND NOT pg_has_role(r.oid, current_user, 'MEMBER')
		AND NOT pg_has_role(current_user, r.oid, 'MEMBER') FROM pg_roles r WHERE r.rolname=$1`, role).Scan(&separate); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return errors.New("PHALANX_POSTGRES_RUNTIME_ROLE names no existing role")
		}
		return Diagnostic("inspect PostgreSQL runtime role", err)
	}
	if !separate {
		return errors.New("PHALANX_POSTGRES_RUNTIME_ROLE must be a separate non-superuser role, not the admin owner")
	}
	for _, statement := range RuntimeGrants(role) {
		if _, err := tx.ExecContext(ctx, statement); err != nil {
			return Diagnostic("grant PostgreSQL runtime privileges", err)
		}
	}
	return nil
}

// requireRuntimeGrants refuses a schema change that would leave any separate role
// already writing Phalanx state without the documented grants on every object.
func requireRuntimeGrants(ctx context.Context, tx *sql.Tx) error {
	var missing int
	// CASE keeps each privilege function off other relation kinds, such as TOAST tables.
	if err := tx.QueryRowContext(ctx, `WITH owner AS (SELECT relowner FROM pg_class WHERE oid='phalanx.executions'::regclass),
		runtime AS (SELECT r.oid FROM pg_roles r, owner WHERE NOT r.rolsuper AND r.rolname !~ '^pg_'
			AND has_table_privilege(r.oid, 'phalanx.executions', 'INSERT') AND NOT pg_has_role(r.oid, owner.relowner, 'USAGE'))
		SELECT count(*) FROM runtime WHERE NOT has_schema_privilege(runtime.oid, 'phalanx', 'USAGE')
			OR EXISTS (SELECT FROM pg_class c WHERE c.relnamespace='phalanx'::regnamespace
				AND CASE WHEN c.relkind IN ('r','p') THEN NOT (has_table_privilege(runtime.oid, c.oid, 'SELECT') AND (c.relname = ANY($1) OR
					(has_table_privilege(runtime.oid, c.oid, 'INSERT') AND has_table_privilege(runtime.oid, c.oid, 'UPDATE')
					AND has_table_privilege(runtime.oid, c.oid, 'DELETE'))))
				WHEN c.relkind='S' THEN NOT has_sequence_privilege(runtime.oid, c.oid, 'USAGE') ELSE false END)
			OR EXISTS (SELECT FROM pg_proc p WHERE p.pronamespace='phalanx'::regnamespace
				AND NOT has_function_privilege(runtime.oid, p.oid, 'EXECUTE'))`, runtimeReadOnly).Scan(&missing); err != nil {
		return Diagnostic("verify PostgreSQL runtime privileges", err)
	}
	if missing > 0 {
		return fmt.Errorf("schema change refused: %d runtime role(s) would lack the documented grants on Phalanx objects; "+
			"set PHALANX_POSTGRES_RUNTIME_ROLE to reapply them in the same transaction", missing)
	}
	return nil
}

func RequireEmpty(ctx context.Context, tx Queryer) error {
	// Refuse user objects anywhere in this dedicated database, not just phalanx.
	var occupied bool
	err := tx.QueryRowContext(ctx, `SELECT
			EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public', 'information_schema'))
			OR EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
				WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema')
			OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
				WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema')
			OR EXISTS (SELECT FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
				WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema')
			OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')
			OR EXISTS (SELECT FROM pg_largeobject_metadata)`).Scan(&occupied)
	if err != nil {
		return Diagnostic("inspect empty PostgreSQL database", err)
	}
	if occupied {
		return errors.New("initialize refused: PostgreSQL database is foreign, nonempty or partially initialized")
	}
	return nil
}

// Inspect validates the migration ledger against this binary's migrations.
func Inspect(ctx context.Context, tx Queryer) (Version, error) {
	set, err := migrationSet()
	if err != nil {
		return Version{}, err
	}
	return inspect(ctx, tx, set)
}

// MigrationChecksums maps each embedded migration name to its checksum.
func MigrationChecksums() (map[string]string, error) {
	set, err := migrationSet()
	if err != nil {
		return nil, err
	}
	result := make(map[string]string, len(set))
	for _, migration := range set {
		result[migration.name] = migration.checksum
	}
	return result, nil
}
