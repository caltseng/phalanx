package pgadmin

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres"
)

// fixture mirrors the postgres package fixture: each test gets a uniquely
// named disposable DATABASE from the explicit PHALANX_TEST_POSTGRES_DSN.
func fixture(t *testing.T) (*sql.DB, string) {
	t.Helper()
	dsn := os.Getenv("PHALANX_TEST_POSTGRES_DSN")
	if dsn == "" {
		if os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") == "1" {
			t.Fatal("PHALANX_TEST_POSTGRES_DSN required for real PostgreSQL acceptance")
		}
		t.Skip("real PostgreSQL fixture requires explicit PHALANX_TEST_POSTGRES_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	control, err := postgres.OpenAdmin(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { control.Close() })
	var fsync string
	if err := control.QueryRowContext(ctx, "SHOW fsync").Scan(&fsync); err != nil || fsync != "on" {
		t.Fatal("PostgreSQL acceptance requires production fsync", postgres.Diagnostic("inspect durability", err))
	}
	name := fmt.Sprintf("phalanx_pg02_test_%d", time.Now().UnixNano())
	if _, err := control.ExecContext(ctx, `CREATE DATABASE "`+name+`" TEMPLATE template0 ENCODING 'UTF8'`); err != nil {
		t.Fatal(postgres.Diagnostic("create disposable test database", err))
	}
	t.Cleanup(func() {
		if _, err := control.Exec(`DROP DATABASE "` + name + `" WITH (FORCE)`); err != nil {
			t.Error(postgres.Diagnostic("drop disposable test database", err))
		}
	})
	uri, err := url.Parse(dsn)
	if err != nil {
		t.Fatal("invalid fixture URL")
	}
	uri.Path = "/" + name
	db, err := postgres.OpenAdmin(ctx, uri.String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	return db, uri.String()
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
