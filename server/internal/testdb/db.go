// Package testdb owns disposable DDL-only Go test databases built from sqlite.Schema.
package testdb

import (
	"database/sql"
	"fmt"
	"path/filepath"
	"regexp"
	"slices"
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
		for _, statement := range slices.Backward(strings.SplitAfter(upgrade, ";\n")) {
			statement = strings.TrimSpace(statement)
			switch statement {
			case "":
			case fmt.Sprintf("PRAGMA user_version=%d;", from+1):
				replace(statement, fmt.Sprintf("PRAGMA user_version=%d;", from))
			default:
				if alter, ok := strings.CutPrefix(statement, "ALTER TABLE "); ok {
					before, after := reverseAddedColumn(t, ddl, alter)
					replace(before, after)
				} else {
					replace(statement+"\n\n", "")
				}
			}
		}
	}
	return ddl
}

func reverseAddedColumn(t testing.TB, ddl, alter string) (string, string) {
	t.Helper()
	table, column, ok := strings.Cut(strings.TrimSuffix(alter, ";"), " ADD COLUMN ")
	if !ok {
		t.Fatalf("unsupported additive fixture statement: ALTER TABLE %s", alter)
	}
	start := regexp.MustCompile(`(?m)^CREATE TABLE ` + regexp.QuoteMeta(table) + `[ \t]*\(`).FindStringIndex(ddl)
	if start == nil {
		t.Fatalf("schema is missing the CREATE TABLE for %q", table)
	}
	body, _, ok := strings.Cut(ddl[start[0]:], ";\n")
	// SQLite folds ADD COLUMN into CREATE TABLE with a comma and a space.
	added := ", " + column
	if !ok || strings.Count(body, added) != 1 {
		t.Fatalf("schema does not contain added column %q exactly once in %q", column, table)
	}
	return body + ";", strings.Replace(body, added, "", 1) + ";"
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
