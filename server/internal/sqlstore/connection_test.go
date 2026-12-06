package sqlstore

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/caltseng/phalanx/server/internal/storage"
	_ "modernc.org/sqlite"
)

// schemaDatabase avoids testdb, which imports sqlite and therefore this package.
func schemaDatabase(t *testing.T) *sql.DB {
	t.Helper()
	ddl, err := os.ReadFile(filepath.Join("..", "sqlite", "schema.sql"))
	if err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite", filepath.Join(t.TempDir(), "fixture.sqlite3"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	if _, err := db.Exec(string(ddl)); err != nil {
		t.Fatal(err)
	}
	return db
}

func TestQueryBoundaryTranslatesBeforeReturning(t *testing.T) {
	db := schemaDatabase(t)
	ctx := context.Background()
	conn, err := db.Conn(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	translated := errors.New("translated driver failure")
	tx := New(ctx, conn, SQLite, func(err error) error {
		if err != nil {
			return translated
		}
		return nil
	})
	if _, err := tx.Repository("absent"); !errors.Is(err, storage.ErrNotFound) {
		t.Fatal("single-row scan did not translate missing record", err)
	}
	if _, err := tx.LatestReply("absent"); err != nil {
		t.Fatal("optional query did not consume translated missing record", err)
	}
	if _, err := tx.conn.ExecContext(ctx, "INSERT INTO missing VALUES(1)"); err != translated {
		t.Fatal("mutation error escaped translation", err)
	}
	if _, err := tx.conn.QueryContext(ctx, "SELECT * FROM missing"); err != translated {
		t.Fatal("query error escaped translation", err)
	}
	var invalid int
	if err := tx.conn.QueryRowContext(ctx, "SELECT 'not a number'").Scan(&invalid); err != translated {
		t.Fatal("single-row decode error escaped translation", err)
	}
	rows, err := tx.conn.QueryContext(ctx, "SELECT 'not a number'")
	if err != nil {
		t.Fatal(err)
	}
	if !rows.Next() {
		t.Fatal("expected row", rows.Err())
	}
	if err := rows.Scan(&invalid); err != translated {
		t.Fatal("multi-row decode error escaped translation", err)
	}
	if err := rows.Close(); err != nil {
		t.Fatal(err)
	}
	rows, err = tx.conn.QueryContext(ctx, "SELECT 1 UNION ALL SELECT abs(-9223372036854775808)")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	for rows.Next() {
		if err := rows.Scan(&invalid); err != nil {
			t.Fatal(err)
		}
	}
	if err := rows.Err(); err != translated {
		t.Fatal("iteration error escaped translation", err)
	}
}

func TestPostgresBindingPreservesLiteralQuestionMarksAndValues(t *testing.T) {
	c := connection{dialect: Postgres}
	var absent *string
	empty := ""
	query, args := c.bind("SELECT '?', 'it''s ?', ?, ?, ?, ?, ?", []any{"nul\x00value", absent, &empty, true, int64(7)})
	if query != "SELECT '?', 'it''s ?', $1, $2, $3, $4, $5" {
		t.Fatal("literal changed or placeholder numbering drifted", query)
	}
	if string(args[0].([]byte)) != "nul\x00value" || args[1] != nil ||
		args[2] == nil || len(args[2].([]byte)) != 0 || args[3] != int64(1) || args[4] != int64(7) {
		t.Fatal("logical strings, NULL, empty bytes, boolean or integer binding changed", args)
	}
}
