// Package testdb owns disposable DDL-only Go test databases built from sqlite.Schema.
package testdb

import (
	"database/sql"
	"path/filepath"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
)

// Schema returns the canonical schema26 DDL so tests can derive exact
// historical variants from it.
func Schema() string {
	return sqlite.Schema()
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
