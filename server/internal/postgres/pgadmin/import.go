package pgadmin

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"net/url"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/caltseng/phalanx/server/internal/sqlite"
)

// Exact sqlite_schema identity, including indexes, checks and triggers. The
// Go SQLite fixture is checked against this digest.
const sourceSchema26 = sqlite.Schema26Identity

// Exact identity of the documented retained-26 variant (see
// server/internal/postgres/README.md#retained-26-import-variant): schema26 plus the retired
// executions.queue_affinity and dispatch_settings.aging_seconds columns, their
// queue indexes, github_observations_latest and an older pickup_json default.
const sourceSchema26Retained = "e328848b472db4bd7c9122e9148dac15d99b2be101e2dc90378d71a3d90b1f6f"

// retainedColumn names the migration-5 table that losslessly preserves a
// retired source column, keyed by the source row's "id" column.
type retainedColumn struct {
	table string
	key   string
}

type sourceVariant struct {
	name     string
	version  int
	retained map[[2]string]retainedColumn
	// absent lists logical tables the source schema predates; they import empty.
	absent map[string]bool
}

// Exact identity of canonical schema27: schema26 plus dispatch_pauses.
const sourceSchema27 = sqlite.Schema27Identity

// Exact identity of canonical schema28: schema27 plus dispatch_pauses.resume_at.
const sourceSchema28 = sqlite.Schema28Identity

// Exact identity of canonical schema29: schema28 plus provider_quotas and quota_settings.
const sourceSchema29 = sqlite.Schema29Identity
const sourceSchema30 = sqlite.Schema30Identity

var schema28Absent = map[string]bool{
	"provider_quotas": true, "quota_settings": true, "captain_briefings": true,
}
var schema29Absent = map[string]bool{"captain_briefings": true}

var schema27Absent = map[string]bool{"provider_quotas": true, "quota_settings": true, "captain_briefings": true}

var schema26Absent = map[string]bool{"dispatch_pauses": true, "provider_quotas": true, "quota_settings": true,
	"captain_briefings": true}

// Only exact recognized identities import; every other drift is refused.
var sourceVariants = map[string]sourceVariant{
	sourceSchema26: {version: 26, absent: schema26Absent},
	sourceSchema26Retained: {name: "retained-26", version: 26, absent: schema26Absent, retained: map[[2]string]retainedColumn{
		{"executions", "queue_affinity"}:       {table: "retained_execution_affinity", key: "execution_id"},
		{"dispatch_settings", "aging_seconds"}: {table: "retained_dispatch_aging", key: "id"},
	}},
	sourceSchema27: {version: 27, absent: schema27Absent},
	sourceSchema28: {version: 28, absent: schema28Absent},
	sourceSchema29: {version: 29, absent: schema29Absent},
	sourceSchema30: {version: 30},
}

var logicalTables = strings.Fields(`attempts captain_actions captains dependency_audit
	dependency_refresh_jobs dispatch_pauses dispatch_settings executions flags github_observations
	issue_scout_decisions issue_scout_passes issue_scout_settings issue_sources item_titles
	local_check_results 	operator_change operator_pr operator_progress provider_quotas quota_settings captain_briefings
	reconciler_heartbeats report_drafts report_finalizations reports repositories request_receipts session_archives
	transition_history work_dependencies work_items writer_usage writers`)

type TableDigest struct {
	Rows   int64  `json:"rows"`
	SHA256 string `json:"sha256"`
}

type Manifest struct {
	Format            string                 `json:"format"`
	Verified          bool                   `json:"verified"`
	SourceSchema      string                 `json:"source_schema"`
	SourceVariant     string                 `json:"source_variant,omitempty"`
	SourceFingerprint string                 `json:"source_fingerprint"`
	ToolRevision      string                 `json:"tool_revision"`
	Migrations        map[string]string      `json:"migrations"`
	Tables            map[string]TableDigest `json:"tables"`
	TargetTables      map[string]TableDigest `json:"target_tables"`
	Discrepancies     []string               `json:"discrepancies"`
}

type sourceColumn struct {
	name     string
	kind     string
	hidden   int
	retained *retainedColumn
}

type sourceTable struct {
	name    string
	columns []sourceColumn
	rowid   bool
}

func quoted(name string) string { return `"` + strings.ReplaceAll(name, `"`, `""`) + `"` }

func hashField(h hash.Hash, body []byte) {
	var size [8]byte
	binary.BigEndian.PutUint64(size[:], uint64(len(body)))
	h.Write(size[:])
	h.Write(body)
}

func schemaIdentity(ctx context.Context, tx *sql.Tx) (string, error) {
	return sqlite.SchemaIdentity(ctx, tx)
}

func sourceInventory(ctx context.Context, tx *sql.Tx, variant sourceVariant) ([]sourceTable, error) {
	var result []sourceTable
	for _, name := range logicalTables {
		if variant.absent[name] {
			continue
		}
		var ddl string
		if err := tx.QueryRowContext(ctx, "SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", name).Scan(&ddl); err != nil {
			return nil, errors.New("SQLite source table missing")
		}
		table := sourceTable{name: name, rowid: !strings.Contains(ddl, "WITHOUT ROWID")}
		rows, err := tx.QueryContext(ctx, "PRAGMA table_xinfo("+quoted(name)+")")
		if err != nil {
			return nil, errors.New("cannot inspect source columns")
		}
		for rows.Next() {
			var cid, notnull, pk int
			var defaultValue any
			var col sourceColumn
			if err := rows.Scan(&cid, &col.name, &col.kind, &notnull, &defaultValue, &pk, &col.hidden); err != nil {
				rows.Close()
				return nil, errors.New("cannot decode source columns")
			}
			if retained, ok := variant.retained[[2]string{name, col.name}]; ok {
				col.retained = &retained
			}
			table.columns = append(table.columns, col)
		}
		err = rows.Err()
		rows.Close()
		if err != nil {
			return nil, errors.New("cannot read source columns")
		}
		result = append(result, table)
	}
	return result, nil
}

func tableQuery(table sourceTable, postgres bool) string {
	var columns, order []string
	if table.rowid {
		identity := "rowid"
		if postgres {
			identity = "insertion_order"
		}
		columns = append(columns, identity)
		order = append(order, identity)
	}
	for _, column := range table.columns {
		if postgres && column.retained != nil {
			// Reconstruct the complete source row; a missing preserved value
			// reads as NULL and fails digest verification.
			columns = append(columns, "(SELECT r."+quoted(column.name)+" FROM phalanx."+quoted(column.retained.table)+
				" r WHERE r."+quoted(column.retained.key)+"=phalanx."+quoted(table.name)+".id)")
		} else {
			columns = append(columns, quoted(column.name))
		}
		if !table.rowid {
			order = append(order, quoted(column.name))
		}
	}
	prefix := ""
	if postgres {
		prefix = "phalanx."
	}
	return "SELECT " + strings.Join(columns, ",") + " FROM " + prefix + quoted(table.name) + " ORDER BY " + strings.Join(order, ",")
}

func canonicalValue(value any, numeric bool) (any, error) {
	if value == nil {
		return nil, nil
	}
	if numeric {
		if number, ok := value.(int64); ok {
			return number, nil
		}
		return nil, errors.New("schema26 integer column contains a non-integer")
	}
	switch value := value.(type) {
	case string:
		return []byte(value), nil
	case []byte:
		return value, nil
	case int64:
		return []byte(strconv.FormatInt(value, 10)), nil
	case float64:
		return []byte(strconv.FormatFloat(value, 'g', -1, 64)), nil
	case bool:
		return []byte(strconv.FormatBool(value)), nil
	case time.Time:
		return []byte(value.UTC().Format(time.RFC3339Nano)), nil
	default:
		return nil, errors.New("unsupported schema26 storage class")
	}
}

func scanLogical(ctx context.Context, tx *sql.Tx, table sourceTable, pg bool, visit func([]any) error) (TableDigest, error) {
	result := TableDigest{}
	rows, err := tx.QueryContext(ctx, tableQuery(table, pg))
	if err != nil {
		return result, fmt.Errorf("cannot read logical table %s", table.name)
	}
	defer rows.Close()
	h := sha256.New()
	for rows.Next() {
		count := len(table.columns)
		if table.rowid {
			count++
		}
		values, pointers := make([]any, count), make([]any, count)
		for i := range values {
			pointers[i] = &values[i]
		}
		if err := rows.Scan(pointers...); err != nil {
			return result, fmt.Errorf("cannot decode logical table %s", table.name)
		}
		for i := range values {
			numeric := table.rowid && i == 0
			col := i
			if table.rowid {
				col--
			}
			if col >= 0 {
				numeric = table.columns[col].kind == "INTEGER"
			}
			value, err := canonicalValue(values[i], numeric)
			if err != nil {
				return result, fmt.Errorf("%s: %w", table.name, err)
			}
			if table.name == "operator_pr" && col >= 0 {
				value = projectionValue(table.columns[col].name, value)
			}
			values[i] = value
			switch value := value.(type) {
			case nil:
				h.Write([]byte{0})
			case int64:
				h.Write([]byte{1})
				hashField(h, []byte(strconv.FormatInt(value, 10)))
			case []byte:
				h.Write([]byte{2})
				hashField(h, value)
			}
		}
		if visit != nil {
			if err := visit(values); err != nil {
				return result, err
			}
		}
		result.Rows++
	}
	if err := rows.Err(); err != nil {
		return result, fmt.Errorf("cannot finish logical table %s", table.name)
	}
	result.SHA256 = hex.EncodeToString(h.Sum(nil))
	return result, nil
}

func projectionValue(column string, value any) any {
	body, ok := value.([]byte)
	if !ok {
		return value
	}
	switch column {
	case "draft", "merged":
		switch string(body) {
		case "true":
			return []byte("1")
		case "false":
			return []byte("0")
		}
	case "number", "additions", "deletions", "duplicate_count":
		if number, err := strconv.ParseInt(string(body), 10, 64); err == nil {
			return []byte(strconv.FormatInt(number, 10))
		}
		if number, err := strconv.ParseFloat(string(body), 64); err == nil || errors.Is(err, strconv.ErrRange) {
			return []byte(strconv.FormatFloat(number, 'g', -1, 64))
		}
	}
	return value
}

func verifyProjections(ctx context.Context, tx *sql.Tx, tables []sourceTable) error {
	var invalid bool
	if err := tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT FROM phalanx.executions e
		LEFT JOIN phalanx.operator_progress p ON e.id=p.execution_id
		WHERE p.execution_id IS NULL OR p.revision_round<1)`).Scan(&invalid); err != nil {
		return postgres.Diagnostic("validate imported progress coverage", err)
	}
	if invalid {
		return errors.New("source progress projection is incomplete or invalid")
	}
	var projection sourceTable
	for _, table := range tables {
		if table.name == "operator_pr" {
			projection = table
			projection.rowid = false
		}
	}
	original, err := scanLogical(ctx, tx, projection, true, nil)
	if err != nil {
		return err
	}
	// Rebuild using the real production projection trigger, compare its full
	// logical contents, then retain the source's exact historical rowids.
	if _, err := tx.ExecContext(ctx, `SAVEPOINT verify_projection;
		DELETE FROM phalanx.operator_pr;
		ALTER TABLE phalanx.github_observations ENABLE TRIGGER operator_pr_update;
		UPDATE phalanx.github_observations SET last_observed_at=last_observed_at`); err != nil {
		return postgres.Diagnostic("rebuild imported PR projection", err)
	}
	rebuilt, err := scanLogical(ctx, tx, projection, true, nil)
	if err != nil {
		return err
	}
	if original != rebuilt {
		return errors.New("source PR projection differs from authoritative observations")
	}
	if _, err := tx.ExecContext(ctx, "ROLLBACK TO SAVEPOINT verify_projection; RELEASE SAVEPOINT verify_projection"); err != nil {
		return postgres.Diagnostic("retain verified historical projection order", err)
	}
	return nil
}

func noPeerSessions(ctx context.Context, tx *sql.Tx) error {
	var peers int
	if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM pg_stat_activity
		WHERE datname=current_database() AND pid<>pg_backend_pid()`).Scan(&peers); err != nil {
		return postgres.Diagnostic("inspect offline target exclusion", err)
	}
	if peers != 0 {
		return errors.New("offline administration refused: target has other connections; stop all target services first")
	}
	return nil
}

// ImportSQLite creates the complete target and its receipt in ONE transaction.
// The source lock and read snapshot remain held through target verification/commit.
func ImportSQLite(ctx context.Context, db *sql.DB, source, revision string) (Manifest, error) {
	return importSQLite(ctx, db, source, revision, nil)
}

func importSQLite(ctx context.Context, db *sql.DB, source, revision string, afterTable func(string, *sql.Tx) error) (Manifest, error) {
	result := Manifest{Format: "phalanx-sqlite26-import-v1", ToolRevision: revision,
		Tables: map[string]TableDigest{}, TargetTables: map[string]TableDigest{},
		Migrations: map[string]string{}, Discrepancies: []string{}}
	if !filepath.IsAbs(source) {
		return result, errors.New("import requires an absolute existing SQLite source")
	}
	owner, err := sqlite.Lock(source)
	if err != nil {
		return result, errors.New("cannot acquire sole SQLite source service ownership")
	}
	defer owner.Close()
	sourcePath := filepath.ToSlash(source)
	if len(sourcePath) > 1 && sourcePath[1] == ':' {
		sourcePath = "/" + sourcePath
	}
	uri := url.URL{Scheme: "file", Path: sourcePath, RawQuery: "mode=ro"}
	sourceDB, err := sql.Open("sqlite", uri.String())
	if err != nil {
		return result, errors.New("cannot open SQLite source read-only")
	}
	defer sourceDB.Close()
	sourceDB.SetMaxOpenConns(1)
	src, err := sourceDB.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return result, errors.New("cannot begin consistent SQLite source snapshot")
	}
	defer src.Rollback()
	var appID, version int
	if err := src.QueryRowContext(ctx, "PRAGMA application_id").Scan(&appID); err != nil || appID != sqlite.ApplicationID {
		return result, errors.New("import requires a Phalanx schema26 through schema30 SQLite source")
	}
	if err := src.QueryRowContext(ctx, "PRAGMA user_version").Scan(&version); err != nil ||
		version < sqlite.OldestUpgradableVersion || version > sqlite.SchemaVersion {
		return result, errors.New("import requires a Phalanx schema26 through schema30 SQLite source")
	}
	var integrity string
	if err := src.QueryRowContext(ctx, "PRAGMA integrity_check").Scan(&integrity); err != nil || integrity != "ok" {
		return result, errors.New("SQLite source integrity check failed")
	}
	fks, err := src.QueryContext(ctx, "PRAGMA foreign_key_check")
	if err != nil {
		return result, errors.New("cannot validate SQLite foreign keys")
	}
	invalid := fks.Next()
	err = fks.Err()
	fks.Close()
	if invalid || err != nil {
		return result, errors.New("SQLite source foreign key check failed")
	}
	result.SourceSchema, err = schemaIdentity(ctx, src)
	variant, known := sourceVariants[result.SourceSchema]
	if err != nil || !known || variant.version != version {
		return result, errors.New("SQLite schema DDL identity mismatch; no compatible import mapping")
	}
	result.SourceVariant = variant.name
	tables, err := sourceInventory(ctx, src, variant)
	if err != nil {
		return result, err
	}
	retainedFound := 0
	for _, table := range tables {
		for _, column := range table.columns {
			if column.retained != nil {
				retainedFound++
			}
		}
	}
	if retainedFound != len(variant.retained) {
		return result, errors.New("SQLite schema26 variant columns are incomplete; no compatible import mapping")
	}
	fingerprint := sha256.New()
	hashField(fingerprint, []byte(result.SourceSchema))
	for _, table := range tables {
		digest, err := scanLogical(ctx, src, table, false, nil)
		if err != nil {
			return result, err
		}
		result.Tables[table.name] = digest
		hashField(fingerprint, []byte(table.name))
		hashField(fingerprint, []byte(fmt.Sprintf("%d:%s", digest.Rows, digest.SHA256)))
	}
	result.SourceFingerprint = hex.EncodeToString(fingerprint.Sum(nil))
	target, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelReadCommitted})
	if err != nil {
		return result, postgres.Diagnostic("begin PostgreSQL import", err)
	}
	defer target.Rollback()
	if err := postgres.LockSchema(ctx, target, true); err != nil {
		return result, err
	}
	if err := noPeerSessions(ctx, target); err != nil {
		return result, err
	}
	var receiptExists bool
	if err := target.QueryRowContext(ctx, "SELECT to_regclass('phalanx.import_receipt') IS NOT NULL").Scan(&receiptExists); err != nil {
		return result, postgres.Diagnostic("inspect import receipt", err)
	}
	if receiptExists {
		if _, err := postgres.Administer(ctx, target, "version"); err != nil {
			return result, err
		}
		var previous string
		var raw []byte
		err := target.QueryRowContext(ctx, "SELECT source_fingerprint,manifest FROM phalanx.import_receipt WHERE id=1").Scan(&previous, &raw)
		if err == nil && previous == result.SourceFingerprint {
			if err := json.Unmarshal(raw, &result); err != nil {
				return result, errors.New("stored import receipt is invalid")
			}
			return result, nil
		}
		return result, errors.New("import refused: nonempty target or changed source; use a new empty database")
	}
	if _, err := postgres.Administer(ctx, target, "initialize"); err != nil {
		return result, err
	}
	if checksums, err := postgres.MigrationChecksums(); err == nil {
		result.Migrations = checksums
	}
	// Defer FKs, but keep CHECK/unique/outcome/bucket triggers active. Suppress
	// only derived side effects; historical progress/counters are source data.
	var constraints [][2]string
	rows, err := target.QueryContext(ctx, `SELECT c.relname,k.conname FROM pg_constraint k
		JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
		WHERE n.nspname='phalanx' AND k.contype='f'`)
	if err != nil {
		return result, postgres.Diagnostic("inspect import foreign keys", err)
	}
	for rows.Next() {
		var pair [2]string
		if err := rows.Scan(&pair[0], &pair[1]); err != nil {
			rows.Close()
			return result, postgres.Diagnostic("decode import foreign keys", err)
		}
		constraints = append(constraints, pair)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return result, postgres.Diagnostic("read import foreign keys", err)
	}
	for _, pair := range constraints {
		if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(pair[0])+" ALTER CONSTRAINT "+quoted(pair[1])+" DEFERRABLE INITIALLY DEFERRED"); err != nil {
			return result, postgres.Diagnostic("defer import foreign keys", err)
		}
	}
	for _, table := range tables {
		if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(table.name)+" DISABLE TRIGGER USER"); err != nil {
			return result, postgres.Diagnostic("suspend import projection triggers", err)
		}
	}
	// Re-enable all invariant triggers before inserting unrestricted data.
	for _, item := range [][2]string{{"repositories", "repositories_remote_unique"}, {"github_observations", "github_observations_key_unique"}, {"executions", "execution_outcome"}} {
		if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(item[0])+" ENABLE TRIGGER "+quoted(item[1])); err != nil {
			return result, postgres.Diagnostic("enable import invariant trigger", err)
		}
	}
	for _, table := range tables {
		if _, err := target.ExecContext(ctx, "DELETE FROM phalanx."+quoted(table.name)); err != nil {
			return result, postgres.Diagnostic("remove new target seed", err)
		}
		var columns, placeholders []string
		if table.rowid {
			columns = append(columns, "insertion_order")
		}
		key := -1
		for i, column := range table.columns {
			if column.name == "id" {
				key = i
			}
			if column.hidden == 0 && column.retained == nil && !(table.name == "executions" && column.name == "outcome") {
				columns = append(columns, quoted(column.name))
			}
		}
		for i := range columns {
			placeholders = append(placeholders, fmt.Sprintf("$%d", i+1))
		}
		insert := "INSERT INTO phalanx." + quoted(table.name) + "(" + strings.Join(columns, ",") + ") VALUES (" + strings.Join(placeholders, ",") + ")"
		_, err := scanLogical(ctx, src, table, false, func(values []any) error {
			var args []any
			offset := 0
			if table.rowid {
				args = append(args, values[0])
				offset = 1
			}
			for i, column := range table.columns {
				if column.hidden == 0 && column.retained == nil && !(table.name == "executions" && column.name == "outcome") {
					args = append(args, values[i+offset])
				}
			}
			if _, err := target.ExecContext(ctx, insert, args...); err != nil {
				return postgres.Diagnostic("import table "+table.name, err)
			}
			for i, column := range table.columns {
				if column.retained == nil {
					continue
				}
				if key < 0 {
					return fmt.Errorf("import table %s: retained column has no source key", table.name)
				}
				preserve := "INSERT INTO phalanx." + quoted(column.retained.table) + "(" + quoted(column.retained.key) + "," + quoted(column.name) + ") VALUES ($1,$2)"
				if _, err := target.ExecContext(ctx, preserve, values[key+offset], values[i+offset]); err != nil {
					return postgres.Diagnostic("preserve retained column "+table.name+"."+column.name, err)
				}
			}
			return nil
		})
		if err != nil {
			return result, err
		}
		if afterTable != nil {
			if err := afterTable(table.name, target); err != nil {
				return result, err
			}
		}
	}
	if _, err := target.ExecContext(ctx, "SET CONSTRAINTS ALL IMMEDIATE"); err != nil {
		return result, postgres.Diagnostic("validate imported foreign keys", err)
	}
	if err := verifyProjections(ctx, target, tables); err != nil {
		return result, err
	}
	for _, pair := range constraints {
		if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(pair[0])+" ALTER CONSTRAINT "+quoted(pair[1])+" NOT DEFERRABLE"); err != nil {
			return result, postgres.Diagnostic("restore foreign key contract", err)
		}
	}
	for _, table := range tables {
		if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(table.name)+" ENABLE TRIGGER USER"); err != nil {
			return result, postgres.Diagnostic("restore import triggers", err)
		}
		if table.rowid {
			// Identity sequences are transactional DDL here: failed imports leave
			// neither schema nor sequence state behind.
			var next int64
			if err := target.QueryRowContext(ctx, "SELECT greatest(coalesce(max(insertion_order),0),0)+1 FROM phalanx."+quoted(table.name)).Scan(&next); err != nil {
				return result, postgres.Diagnostic("inspect imported order", err)
			}
			if _, err := target.ExecContext(ctx, "ALTER TABLE phalanx."+quoted(table.name)+" ALTER COLUMN insertion_order RESTART WITH "+strconv.FormatInt(next, 10)); err != nil {
				return result, postgres.Diagnostic("advance imported sequence", err)
			}
		}
		digest, err := scanLogical(ctx, target, table, true, nil)
		if err != nil {
			return result, err
		}
		result.TargetTables[table.name] = digest
		if digest != result.Tables[table.name] {
			result.Discrepancies = append(result.Discrepancies, table.name)
		}
	}
	if len(result.Discrepancies) != 0 {
		return result, errors.New("import verification failed: logical table digests differ; transaction rolled back")
	}
	result.Verified = true
	raw, err := json.Marshal(result)
	if err != nil {
		return result, errors.New("cannot encode sanitized import manifest")
	}
	if _, err := target.ExecContext(ctx, "INSERT INTO phalanx.import_receipt VALUES (1,$1,$2)", result.SourceFingerprint, raw); err != nil {
		return result, postgres.Diagnostic("record exact-source import receipt", err)
	}
	if err := target.Commit(); err != nil {
		return result, errors.New("import COMMIT outcome unknown; retry exact unchanged source to reconcile its receipt")
	}
	return result, nil
}
