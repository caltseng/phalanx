package pgadmin

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	osexec "os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"strings"

	"github.com/caltseng/phalanx/server/internal/postgres"
)

type BackupManifest struct {
	Format       string                  `json:"format"`
	ToolRevision string                  `json:"tool_revision"`
	Postgres     int                     `json:"postgres_major"`
	Migrations   map[string]string       `json:"migrations"`
	Tables       map[string]TableDigest  `json:"tables"`
	DumpSHA256   string                  `json:"dump_sha256"`
	Sequences    map[string]SequenceHead `json:"sequences"`
}

type SequenceHead struct {
	LastValue int64 `json:"last_value"`
	Called    bool  `json:"is_called"`
}

func sequenceHeads(ctx context.Context, tx *sql.Tx) (map[string]SequenceHead, error) {
	rows, err := tx.QueryContext(ctx, `SELECT c.relname FROM pg_class c JOIN pg_namespace n
		ON n.oid=c.relnamespace WHERE n.nspname='phalanx' AND c.relkind='S' ORDER BY c.relname`)
	if err != nil {
		return nil, postgres.Diagnostic("inspect sequence inventory", err)
	}
	var names []string
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			rows.Close()
			return nil, postgres.Diagnostic("decode sequence inventory", err)
		}
		names = append(names, name)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return nil, postgres.Diagnostic("read sequence inventory", err)
	}
	result := map[string]SequenceHead{}
	for _, name := range names {
		var head SequenceHead
		if err := tx.QueryRowContext(ctx, "SELECT last_value,is_called FROM phalanx."+quoted(name)).Scan(&head.LastValue, &head.Called); err != nil {
			return nil, postgres.Diagnostic("read sequence head", err)
		}
		result[name] = head
	}
	return result, nil
}

var postgres17Version = regexp.MustCompile(`\(PostgreSQL\) 17\.[0-9]+`)

func checkedTool(ctx context.Context, directory, name string) (string, error) {
	if !filepath.IsAbs(directory) {
		return "", errors.New("select an absolute reviewed PHALANX_PG_BIN directory")
	}
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	path := filepath.Join(directory, name)
	output, err := osexec.CommandContext(ctx, path, "--version").Output()
	if err != nil || !postgres17Version.Match(output) {
		return "", errors.New("compatible PostgreSQL 17 pg_dump/pg_restore tooling is required")
	}
	return path, nil
}

func toolEnvironment(dsn string) ([]string, error) {
	config, err := postgres.ConnectionConfig(dsn)
	if err != nil {
		return nil, err
	}
	env := []string{}
	for _, entry := range os.Environ() {
		key, _, _ := strings.Cut(entry, "=")
		if !strings.HasPrefix(strings.ToUpper(key), "PG") && !strings.HasPrefix(strings.ToUpper(key), "PHALANX_") {
			env = append(env, entry)
		}
	}
	uri, err := url.Parse(dsn)
	if err != nil {
		return nil, errors.New("invalid explicit PostgreSQL connection URL")
	}
	// Pass only explicit libpq identity/TLS fields, never pgx-only parameters
	// or ambient credentials. DSNs and passwords stay out of argv and logs.
	env = append(env, "PGDATABASE="+config.Database, "PGUSER="+config.User, "PGPASSWORD="+config.Password,
		"PGHOST="+config.Host, "PGPORT="+fmt.Sprint(config.Port),
		"PGSSLMODE="+uri.Query().Get("sslmode"), "PGPASSFILE="+os.DevNull,
		"PGAPPNAME=phalanx-offline-recovery", "PGCONNECT_TIMEOUT=4",
		"PGOPTIONS=-c search_path=pg_catalog,phalanx")
	for _, field := range []string{"sslcert", "sslkey", "sslrootcert", "sslpassword"} {
		env = append(env, "PG"+strings.ToUpper(field)+"="+uri.Query().Get(field))
	}
	return env, nil
}

func executeTool(ctx context.Context, tool string, env []string, args ...string) error {
	command := osexec.CommandContext(ctx, tool, args...)
	command.Env = env
	var diagnostic bytes.Buffer
	command.Stdout, command.Stderr = io.Discard, &diagnostic
	if err := command.Run(); err != nil {
		for _, reason := range []string{"invalid URI query parameter", "invalid connection option", "invalid integer value", "invalid snapshot identifier", "permission denied", "could not open output file", "server version mismatch", "could not connect", "no password supplied", "unrecognized configuration parameter"} {
			if strings.Contains(diagnostic.String(), reason) {
				return fmt.Errorf("PostgreSQL tool failed (%s); destination incomplete; use a new destination after correcting tooling/permissions", reason)
			}
		}
		var exit *osexec.ExitError
		if errors.As(err, &exit) {
			return fmt.Errorf("PostgreSQL backup/restore tool failed (exit %d); destination incomplete; use a new destination and verify tooling/permissions", exit.ExitCode())
		}
		return errors.New("cannot start PostgreSQL backup/restore tool; verify executable and destination permissions")
	}
	return nil
}

func targetInventory(ctx context.Context, tx *sql.Tx) ([]sourceTable, error) {
	rows, err := tx.QueryContext(ctx, `SELECT table_name,column_name,data_type FROM information_schema.columns
		WHERE table_schema='phalanx' ORDER BY table_name,ordinal_position`)
	if err != nil {
		return nil, postgres.Diagnostic("inspect backup table inventory", err)
	}
	defer rows.Close()
	var result []sourceTable
	for rows.Next() {
		var table, column, kind string
		if err := rows.Scan(&table, &column, &kind); err != nil {
			return nil, postgres.Diagnostic("decode backup table inventory", err)
		}
		if len(result) == 0 || result[len(result)-1].name != table {
			result = append(result, sourceTable{name: table})
		}
		current := &result[len(result)-1]
		if column == "insertion_order" {
			current.rowid = true
			continue
		}
		logicalKind := "TEXT"
		if kind == "bigint" {
			logicalKind = "INTEGER"
		}
		current.columns = append(current.columns, sourceColumn{name: column, kind: logicalKind})
	}
	return result, postgres.Diagnostic("read backup table inventory", rows.Err())
}

func targetDigests(ctx context.Context, tx *sql.Tx) (map[string]TableDigest, error) {
	tables, err := targetInventory(ctx, tx)
	if err != nil {
		return nil, err
	}
	result := map[string]TableDigest{}
	for _, table := range tables {
		digest, err := scanLogical(ctx, tx, table, true, nil)
		if err != nil {
			return nil, err
		}
		result[table.name] = digest
	}
	return result, nil
}

func fileDigest(path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", errors.New("cannot read PostgreSQL backup artifact")
	}
	defer file.Close()
	h := sha256.New()
	if _, err := io.Copy(h, file); err != nil {
		return "", errors.New("cannot checksum PostgreSQL backup artifact")
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func Backup(ctx context.Context, db *sql.DB, dsn, destination, directory, revision string) (BackupManifest, error) {
	result := BackupManifest{Format: "phalanx-postgres-backup-v1", ToolRevision: revision, Postgres: 17,
		Migrations: map[string]string{}}
	tool, err := checkedTool(ctx, directory, "pg_dump")
	if err != nil {
		return result, err
	}
	env, err := toolEnvironment(dsn)
	if err != nil {
		return result, err
	}
	if !filepath.IsAbs(destination) {
		return result, errors.New("backup requires a new absolute private destination directory")
	}
	if err := os.Mkdir(destination, 0700); err != nil {
		return result, errors.New("backup destination must be a new directory")
	}
	if err := restrictArtifact(destination); err != nil {
		return result, err
	}
	tx, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead})
	if err != nil {
		return result, postgres.Diagnostic("begin PostgreSQL backup snapshot", err)
	}
	defer tx.Rollback()
	if err := postgres.LockSchema(ctx, tx, true); err != nil {
		return result, err
	}
	if err := noPeerSessions(ctx, tx); err != nil {
		return result, err
	}
	version, err := postgres.Inspect(ctx, tx)
	if err != nil || !version.Compatible {
		return result, errors.New("backup requires a compatible verified PostgreSQL ledger and no recovery fence")
	}
	// Partial-index predicates call phalanx.bytes during planning, even for count(*).
	var callable bool
	if err := tx.QueryRowContext(ctx, "SELECT has_function_privilege('phalanx.bytes(text)', 'EXECUTE')").Scan(&callable); err != nil {
		return result, postgres.Diagnostic("inspect backup role privileges", err)
	}
	if !callable {
		return result, errors.New("backup role lacks EXECUTE on phalanx.bytes(text); as the schema owner run GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO <backup role>")
	}
	result.Migrations, err = postgres.MigrationChecksums()
	if err != nil {
		return result, err
	}
	result.Tables, err = targetDigests(ctx, tx)
	if err != nil {
		return result, err
	}
	result.Sequences, err = sequenceHeads(ctx, tx)
	if err != nil {
		return result, err
	}
	var snapshot string
	if err := tx.QueryRowContext(ctx, "SELECT pg_export_snapshot()").Scan(&snapshot); err != nil {
		return result, postgres.Diagnostic("export PostgreSQL backup snapshot", err)
	}
	dump := filepath.Join(destination, "database.dump")
	file, err := os.OpenFile(dump, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return result, errors.New("cannot reserve private PostgreSQL dump artifact")
	}
	if err := file.Close(); err != nil {
		return result, errors.New("cannot close reserved dump artifact")
	}
	if err := restrictArtifact(dump); err != nil {
		return result, err
	}
	if err := executeTool(ctx, tool, env, "--format=custom", "--schema=phalanx", "--no-owner", "--no-acl",
		"--snapshot="+snapshot, "--file="+dump); err != nil {
		return result, err
	}
	result.DumpSHA256, err = fileDigest(dump)
	if err != nil {
		return result, err
	}
	raw, err := json.MarshalIndent(result, "", "  ")
	if err != nil {
		return result, errors.New("cannot encode PostgreSQL backup manifest")
	}
	manifest := filepath.Join(destination, "manifest.json")
	if err := os.WriteFile(manifest, append(raw, '\n'), 0600); err != nil {
		return result, errors.New("cannot persist PostgreSQL backup manifest")
	}
	if err := restrictArtifact(manifest); err != nil {
		return result, err
	}
	// The read-only snapshot is never committed as a domain mutation.
	if err := tx.Rollback(); err != nil {
		return result, postgres.Diagnostic("finish PostgreSQL backup snapshot", err)
	}
	return result, nil
}

func Restore(ctx context.Context, db *sql.DB, dsn, source, directory string) (result BackupManifest, returned error) {
	tool, err := checkedTool(ctx, directory, "pg_restore")
	if err != nil {
		return result, err
	}
	env, err := toolEnvironment(dsn)
	if err != nil {
		return result, err
	}
	if !filepath.IsAbs(source) {
		return result, errors.New("restore requires an absolute backup directory")
	}
	raw, err := os.ReadFile(filepath.Join(source, "manifest.json"))
	if err != nil || json.Unmarshal(raw, &result) != nil || result.Format != "phalanx-postgres-backup-v1" || result.Postgres != 17 {
		return result, errors.New("backup format or PostgreSQL major version is incompatible")
	}
	expected, err := postgres.MigrationChecksums()
	if err != nil {
		return result, err
	}
	if !reflect.DeepEqual(expected, result.Migrations) {
		return result, errors.New("backup migration manifest is incompatible with this binary")
	}
	dump := filepath.Join(source, "database.dump")
	actual, err := fileDigest(dump)
	if err != nil || actual != result.DumpSHA256 {
		return result, errors.New("PostgreSQL backup checksum verification failed")
	}
	conn, err := db.Conn(ctx)
	if err != nil {
		return result, postgres.Diagnostic("acquire restore connection", err)
	}
	defer func() {
		if err := conn.Close(); err != nil && !errors.Is(err, sql.ErrConnDone) {
			returned = errors.Join(returned, postgres.Diagnostic("release restore connection", err))
		}
	}()
	// Pin a session-exclusive lock across the external tool and verification.
	var acquired bool
	if err := conn.QueryRowContext(ctx, "SELECT pg_try_advisory_lock($1)", postgres.SchemaLockKey).Scan(&acquired); err != nil || !acquired {
		postgres.DiscardConn(conn)
		return result, errors.New("cannot acquire exclusive PostgreSQL restore ownership")
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), postgres.AcquisitionTimeout)
		defer cancel()
		var released bool
		if err := conn.QueryRowContext(cleanup, "SELECT pg_advisory_unlock($1)", postgres.SchemaLockKey).Scan(&released); err != nil || !released {
			postgres.DiscardConn(conn)
			returned = errors.Join(returned, errors.New("restore schema unlock failed; discarded connection; inspect verified target before reuse"))
		}
	}()
	tx, err := conn.BeginTx(ctx, nil)
	if err != nil {
		return result, postgres.Diagnostic("begin PostgreSQL restore exclusion", err)
	}
	defer tx.Rollback()
	if err := noPeerSessions(ctx, tx); err != nil {
		return result, err
	}
	if err := postgres.CheckServer(ctx, tx); err != nil {
		return result, err
	}
	if err := postgres.RequireEmpty(ctx, tx); err != nil {
		return result, err
	}
	if _, err := tx.ExecContext(ctx, "CREATE TABLE public.phalanx_restore_fence (incomplete boolean NOT NULL CHECK(incomplete)); INSERT INTO public.phalanx_restore_fence VALUES (true)"); err != nil {
		return result, postgres.Diagnostic("persist PostgreSQL restore fence", err)
	}
	if err := tx.Commit(); err != nil {
		return result, errors.New("restore fence COMMIT outcome unknown; inspect offline; do not start runtime")
	}
	if err := executeTool(ctx, tool, env, "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl",
		"--no-tablespaces", "--dbname=", dump); err != nil {
		return result, err
	}
	verify, err := conn.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead})
	if err != nil {
		return result, postgres.Diagnostic("begin restored data verification", err)
	}
	defer verify.Rollback()
	// Only this successful verification transaction can remove the fence.
	if _, err := verify.ExecContext(ctx, "DROP TABLE public.phalanx_restore_fence"); err != nil {
		return result, postgres.Diagnostic("stage verified restore admission", err)
	}
	version, err := postgres.Inspect(ctx, verify)
	if err != nil || !version.Compatible {
		return result, errors.New("restored migration ledger verification failed; runtime remains fenced")
	}
	digests, err := targetDigests(ctx, verify)
	if err != nil {
		return result, err
	}
	if !reflect.DeepEqual(digests, result.Tables) {
		return result, errors.New("restored logical content digests differ; runtime remains fenced; use a new destination")
	}
	heads, err := sequenceHeads(ctx, verify)
	if err != nil {
		return result, err
	}
	if !reflect.DeepEqual(heads, result.Sequences) {
		return result, errors.New("restored sequence heads differ; runtime remains fenced; use a new destination")
	}
	// --no-acl recreates functions with default PUBLIC EXECUTE; match initialization.
	if _, err := verify.ExecContext(ctx, postgres.RevokePublic); err != nil {
		return result, postgres.Diagnostic("restrict restored PostgreSQL schema access", err)
	}
	if err := verify.Commit(); err != nil {
		return result, errors.New("restore verification COMMIT outcome unknown; inspect version/fence before starting runtime")
	}
	return result, nil
}
