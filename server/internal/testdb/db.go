// Package testdb owns disposable DDL-only Go test databases built from sqlite.Schema.
package testdb

import (
	"database/sql"
	"path/filepath"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
)

// Schema returns the canonical current DDL so tests can derive exact
// historical variants from it.
func Schema() string {
	return sqlite.Schema()
}

// Schema26 derives the previous canonical schema26 DDL by removing exactly the
// statements the schema 27 upgrade adds.
func Schema26(t testing.TB) string {
	t.Helper()
	ddl := strings.Replace(sqlite.Schema(), "PRAGMA user_version=27;", "PRAGMA user_version=26;", 1)
	for _, statement := range strings.SplitAfter(sqlite.Upgrade27(), ";\n") {
		statement = strings.TrimSpace(statement)
		if statement == "" || strings.HasPrefix(statement, "PRAGMA") {
			continue
		}
		if strings.Count(ddl, statement+"\n\n") != 1 {
			t.Fatalf("current schema does not contain upgrade statement exactly once: %q", statement)
		}
		ddl = strings.Replace(ddl, statement+"\n\n", "", 1)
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
