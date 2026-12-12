// Package testdb owns disposable DDL-only Go test databases built from sqlite.Schema.
package testdb

import (
	"database/sql"
	"fmt"
	"path/filepath"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
)

// SchemaAt derives canonical historical DDL by reversing additive upgrades.
func SchemaAt(t testing.TB, version int) string {
	t.Helper()
	if version < sqlite.OldestUpgradableVersion || version > sqlite.SchemaVersion {
		t.Fatalf("unsupported SQLite fixture version %d", version)
	}
	ddl := sqlite.Schema()
	replace := func(old, new string) {
		if strings.Count(ddl, old) != 1 {
			t.Fatalf("schema does not contain upgrade fragment exactly once: %q", old)
		}
		ddl = strings.Replace(ddl, old, new, 1)
	}
	for from := sqlite.SchemaVersion - 1; from >= version; from-- {
		upgrade, err := sqlite.UpgradeSQL(from)
		if err != nil {
			t.Fatal(err)
		}
		for _, statement := range strings.SplitAfter(upgrade, ";\n") {
			statement = strings.TrimSpace(statement)
			switch statement {
			case "":
			case fmt.Sprintf("PRAGMA user_version=%d;", from+1):
				replace(statement, fmt.Sprintf("PRAGMA user_version=%d;", from))
			case "ALTER TABLE dispatch_pauses ADD COLUMN resume_at TEXT;":
				// SQLite folds the added column into the original CREATE TABLE.
				replace("        paused_at TEXT NOT NULL, resume_at TEXT,\n", "        paused_at TEXT NOT NULL,\n")
			default:
				replace(statement+"\n\n", "")
			}
		}
	}
	return ddl
}

func New(t testing.TB) (string, *sql.DB) {
	t.Helper()
	return NewFromSchema(t, sqlite.Schema())
}

// NewFromSchema creates a disposable database from caller-supplied DDL.
func NewFromSchema(t testing.TB, ddl string) (string, *sql.DB) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "fixture.sqlite3")
	db := Open(t, path)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err := tx.Exec(ddl); err != nil {
		t.Fatal(err)
	}
	if err := tx.Commit(); err != nil {
		t.Fatal(err)
	}
	return path, db
}

func Open(t testing.TB, path string) *sql.DB {
	t.Helper()
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := db.Close(); err != nil {
			t.Error(err)
		}
	})
	return db
}
