package pgadmin

import (
	"context"
	"database/sql"
	"testing"

	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/caltseng/phalanx/server/internal/postgres/pgtest"
)

func fixture(t *testing.T) (*sql.DB, string) {
	t.Helper()
	return pgtest.Database(t, postgres.OpenAdmin, postgres.Diagnostic)
}

func initialize(t *testing.T, db *sql.DB) {
	t.Helper()
	if _, err := postgres.Admin(context.Background(), db, "initialize"); err != nil {
		t.Fatal(err)
	}
}

func exec(t *testing.T, db *sql.DB, query string, args ...any) {
	t.Helper()
	if _, err := db.Exec(query, args...); err != nil {
		t.Fatal(postgres.Diagnostic("test SQL", err))
	}
}

func seedExecution(t *testing.T, db *sql.DB) {
	t.Helper()
	exec(t, db, "INSERT INTO phalanx.repositories(id,remote,created_at) VALUES ($1,$2,$3)", []byte("r"), []byte("https://example.invalid/r"), []byte("same"))
	exec(t, db, "INSERT INTO phalanx.work_items(id,repository_id,request_json,created_at) VALUES ($1,$2,$3,$4)", []byte("i"), []byte("r"), []byte(`{"label":"x 😀"}`), []byte("same"))
	exec(t, db, `INSERT INTO phalanx.executions(id,item_id,version,state_json,created_at,updated_at,ready_since)
		VALUES ($1,$2,1,$3,$4,$4,9223372036854775807)`, []byte("e"), []byte("i"), []byte(`{"stage":"development","status":"queued","wait":null,"final_output":null}`), []byte("same"))
}
