package sqlite

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"embed"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"os"
	"path/filepath"

	driver "modernc.org/sqlite"
)

//go:embed schema.sql
var schema string

//go:embed seed.sql
var seed string

//go:embed upgrades/*.sql
var upgrades embed.FS

// OldestUpgradableVersion is the oldest store version Upgrade converts.
const OldestUpgradableVersion = 26

// Identities are consecutive from OldestUpgradableVersion.
var schemaIdentities = [...]string{
	"0dcb83756493575e32e7c2daa6aa08bdcf3ec05373a8bb488b07578a1a27e507", // 26
	"78569cd1402ae0fead177eedcacea956ee23aa86cffeca087ecd854136a963f1",
	"4eab992c8f20093ccc3e9cc55f0dd0098191bf36007ab5e829161672b8e625a9",
	"1c63ea60a39a98046dd05e89d0d146a820e99d392ff03b4e85dc0d5e78a7b5cd",
	"8b89eede865f36ac76d92669fca5216477324a692ffd0fa293be7ef869a9ba39",
	"4a602d38b7cbe7122f08b6571edeb2459d2602e6795a3910485ab53f459bb78c",
	"79ee741da190662cb5f1a2fb137c81f349110b06cf4a91672020afd068a8eb83",
	"8ec538ca5d67920ff9ecd19e0842fe721a7149456b533860c058edae200b90f2",
}

const SchemaVersion = OldestUpgradableVersion + len(schemaIdentities) - 1

// CanonicalIdentity returns the exact DDL identity for a supported version.
func CanonicalIdentity(version int) string {
	return schemaIdentities[version-OldestUpgradableVersion]
}

// AdditiveTable lists store versions reached by additive upgrades. SchemaIdentity
// ignores it so identities stay those of the canonical schemas.
const AdditiveTable = "additive_upgrades"

// servesAdditive refuses a store newer than this build unless every newer
// version was recorded as an additive upgrade.
func servesAdditive(ctx context.Context, conn *sql.Conn, version int) error {
	if version <= SchemaVersion {
		return errUnsupported
	}
	var recorded int
	if err := conn.QueryRowContext(ctx, "SELECT count(*) FROM "+AdditiveTable+" WHERE version>? AND version<=?",
		SchemaVersion, version).Scan(&recorded); err != nil || recorded != version-SchemaVersion {
		return errUnsupported
	}
	return nil
}

type schemaQuerier interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

// SchemaIdentity hashes the exact sqlite_schema DDL, including indexes, checks and triggers.
func SchemaIdentity(ctx context.Context, q schemaQuerier) (string, error) {
	rows, err := q.QueryContext(ctx, `SELECT type,name,tbl_name,sql FROM sqlite_schema
		WHERE name NOT LIKE 'sqlite_%' AND tbl_name <> '`+AdditiveTable+`' ORDER BY type,name`)
	if err != nil {
		return "", errors.New("cannot inspect SQLite schema")
	}
	defer rows.Close()
	h := sha256.New()
	for rows.Next() {
		var kind, name, table, ddl string
		if err := rows.Scan(&kind, &name, &table, &ddl); err != nil {
			return "", errors.New("cannot decode SQLite schema")
		}
		for _, value := range []string{kind, name, table, ddl} {
			HashField(h, []byte(value))
		}
	}
	return hex.EncodeToString(h.Sum(nil)), rows.Err()
}

// HashField writes the length-prefixed field format used in store fingerprints.
func HashField(h hash.Hash, body []byte) {
	var size [8]byte
	binary.BigEndian.PutUint64(size[:], uint64(len(body)))
	h.Write(size[:])
	h.Write(body)
}

// Schema returns the canonical current DDL, including its identity pragmas,
// without the singleton rows Initialize also creates.
func Schema() string {
	return schema
}

// UpgradeSQL returns the reviewed additive conversion from one version to the next.
func UpgradeSQL(from int) (string, error) {
	body, err := upgrades.ReadFile(fmt.Sprintf("upgrades/%03d.sql", from+1))
	return string(body), err
}

var (
	errUnsupported = errors.New("Unsupported Phalanx database identity or schema version; existing stores require explicit offline conversion")
	errJournalMode = errors.New("Phalanx requires SQLite DELETE journal mode")
)

const readJournalMode = "PRAGMA journal_mode"

func readIdentity(ctx context.Context, conn *sql.Conn) (appID, version int, err error) {
	if err = conn.QueryRowContext(ctx, "PRAGMA application_id").Scan(&appID); err != nil {
		return
	}
	err = conn.QueryRowContext(ctx, "PRAGMA user_version").Scan(&version)
	return
}

func requireDeleteJournal(ctx context.Context, conn *sql.Conn, pragma string) error {
	var journal string
	if err := conn.QueryRowContext(ctx, pragma).Scan(&journal); err != nil {
		return err
	}
	if journal != "delete" {
		return errJournalMode
	}
	return nil
}

func immediate(ctx context.Context, conn *sql.Conn, perform func() error) (result error) {
	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	committed := false
	defer func() {
		if !committed {
			_, err := conn.ExecContext(ctx, "ROLLBACK")
			result = errors.Join(result, err)
		}
	}()
	if err := perform(); err != nil {
		return err
	}
	if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
		return err
	}
	committed = true
	return nil
}

// Initialize creates the canonical schema and its singleton rows on an empty
// database, creating the file if needed. A current store is left unchanged; it
// never upgrades one.
func Initialize(path string) (result error) {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	db, err := pool(path, "rwc", 1)
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, db.Close()) }()
	ctx := context.Background()
	conn, err := db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	return immediate(ctx, conn, func() error {
		appID, version, err := readIdentity(ctx, conn)
		if err != nil {
			return err
		}
		if version == 0 {
			var objects int
			if err := conn.QueryRowContext(ctx, "SELECT count(*) FROM sqlite_schema").Scan(&objects); err != nil {
				return err
			}
			if appID != 0 || objects != 0 {
				return errors.New("Database is not an empty SQLite database or a Phalanx store")
			}
		} else if appID != ApplicationID || version != SchemaVersion {
			return errUnsupported
		}
		if err := requireDeleteJournal(ctx, conn, readJournalMode); err != nil {
			return err
		}
		if version == 0 {
			_, err = conn.ExecContext(ctx, schema+seed)
		}
		return err
	})
}

// Upgrade converts a supported canonical store to the current schema in
// one transaction, applying each reviewed step in order. It requires the caller
// to hold the store's ownership lock, leaves a current store unchanged and
// refuses any other identity or version.
func Upgrade(path string) (changed bool, result error) {
	db, err := pool(path, "rw", 1)
	if err != nil {
		return false, err
	}
	defer func() { result = errors.Join(result, db.Close()) }()
	ctx := context.Background()
	conn, err := db.Conn(ctx)
	if err != nil {
		return false, err
	}
	defer conn.Close()
	err = immediate(ctx, conn, func() error {
		appID, version, err := readIdentity(ctx, conn)
		if err != nil {
			return err
		}
		if appID != ApplicationID || version < OldestUpgradableVersion || version > SchemaVersion {
			return errUnsupported
		}
		if err := requireDeleteJournal(ctx, conn, readJournalMode); err != nil {
			return err
		}
		for from := version; from < SchemaVersion; from++ {
			identity, err := SchemaIdentity(ctx, conn)
			if err != nil {
				return err
			}
			if identity != CanonicalIdentity(from) {
				return fmt.Errorf("Upgrade requires exactly canonical schema%d; import a retained or other schema%d variant into PostgreSQL before upgrading", from, from)
			}
			statements, err := UpgradeSQL(from)
			if err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, statements); err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, "CREATE TABLE IF NOT EXISTS "+AdditiveTable+" (version INTEGER PRIMARY KEY) WITHOUT ROWID"); err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, "INSERT OR IGNORE INTO "+AdditiveTable+" VALUES (?)", from+1); err != nil {
				return err
			}
		}
		changed = version != SchemaVersion
		return nil
	})
	return changed && err == nil, err
}

// Snapshot copies a validated online backup of source to a new destination
// path. It never overwrites an existing file.
func Snapshot(source, destination string) (result error) {
	if _, err := os.Lstat(destination); err == nil {
		return fmt.Errorf("%s: %w", destination, os.ErrExist)
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if info, err := os.Stat(source); err != nil {
		return err
	} else if !info.Mode().IsRegular() {
		return errors.New("Snapshot source must be an existing regular file")
	}
	staging, err := os.MkdirTemp(filepath.Dir(destination), ".phalanx-copy-")
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, os.RemoveAll(staging)) }()
	candidate := filepath.Join(staging, "snapshot.sqlite3")
	if err := backup(source, candidate); err != nil {
		return err
	}
	if err := validateSnapshot(candidate); err != nil {
		return err
	}
	return os.Link(candidate, destination)
}

func backup(source, destination string) (result error) {
	db, err := pool(source, "ro", 1)
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, db.Close()) }()
	conn, err := db.Conn(context.Background())
	if err != nil {
		return err
	}
	defer conn.Close()
	return conn.Raw(func(raw any) error {
		creator, ok := raw.(interface {
			NewBackup(string) (*driver.Backup, error)
		})
		if !ok {
			return errors.New("SQLite driver lacks the online backup API")
		}
		backup, err := creator.NewBackup(destination)
		if err != nil {
			return err
		}
		more, err := backup.Step(-1)
		finish := backup.Finish()
		if err == nil && more {
			err = errors.New("SQLite backup remained incomplete")
		}
		return errors.Join(err, finish)
	})
}

func validateSnapshot(path string) (result error) {
	db, err := pool(path, "rw", 1)
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, db.Close()) }()
	ctx := context.Background()
	conn, err := db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	appID, version, err := readIdentity(ctx, conn)
	if err != nil {
		return err
	}
	if appID != ApplicationID || version != SchemaVersion {
		return errUnsupported
	}
	rows, err := conn.QueryContext(ctx, "PRAGMA integrity_check")
	if err != nil {
		return err
	}
	var results []string
	for rows.Next() {
		var line string
		if err := rows.Scan(&line); err != nil {
			rows.Close()
			return err
		}
		results = append(results, line)
	}
	if err := errors.Join(rows.Err(), rows.Close()); err != nil {
		return err
	}
	if len(results) != 1 || results[0] != "ok" {
		return errors.New("SQLite snapshot failed integrity_check")
	}
	return requireDeleteJournal(ctx, conn, readJournalMode+" = DELETE")
}
