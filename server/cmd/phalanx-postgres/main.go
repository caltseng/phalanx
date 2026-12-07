// phalanx-postgres administers a dedicated database without starting HTTP.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"runtime"
	"syscall"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/caltseng/phalanx/server/internal/postgres/pgadmin"
	"github.com/caltseng/phalanx/server/internal/sqlite"
)

var revision = "unversioned"

func run(ctx context.Context, args []string, getenv func(string) string, output io.Writer) error {
	if len(args) == 1 && args[0] == "--build-info" {
		return json.NewEncoder(output).Encode(map[string]any{
			"format": "phalanx-postgres-admin-v1", "revision": revision, "go": runtime.Version(),
			"logical_sqlite_schema": sqlite.SchemaVersion, "migration_version": postgres.SchemaVersion,
		})
	}
	if len(args) == 0 {
		return errors.New("usage: phalanx-postgres initialize|migrate|version|import-sqlite SOURCE|backup DESTINATION|restore SOURCE")
	}
	operation := args[0]
	pathCommand := operation == "import-sqlite" || operation == "backup" || operation == "restore"
	if (pathCommand && len(args) != 2) || (!pathCommand && (len(args) != 1 ||
		(operation != "initialize" && operation != "migrate" && operation != "version"))) {
		return errors.New("invalid offline PostgreSQL administration command")
	}
	if getenv("PHALANX_DB") != "" {
		return errors.New("PostgreSQL administration refuses simultaneously configured PHALANX_DB")
	}
	if storage := getenv("PHALANX_STORAGE"); storage != "" && storage != "postgres" {
		return errors.New("PostgreSQL administration requires PHALANX_STORAGE=postgres or unset")
	}
	deadline := 30 * time.Second
	if pathCommand {
		deadline = 30 * time.Minute
	}
	ctx, cancel := context.WithTimeout(ctx, deadline)
	defer cancel()
	db, err := postgres.OpenAdmin(ctx, getenv("PHALANX_POSTGRES_DSN"))
	if err != nil {
		return err
	}
	defer db.Close()
	var result any
	switch operation {
	case "import-sqlite":
		result, err = pgadmin.ImportSQLite(ctx, db, args[1], revision)
	case "backup":
		result, err = pgadmin.Backup(ctx, db, getenv("PHALANX_POSTGRES_DSN"), args[1], getenv("PHALANX_PG_BIN"), revision)
	case "restore":
		result, err = pgadmin.Restore(ctx, db, getenv("PHALANX_POSTGRES_DSN"), args[1], getenv("PHALANX_PG_BIN"))
	default:
		var version postgres.Version
		var roles []string
		if role := getenv("PHALANX_POSTGRES_RUNTIME_ROLE"); role != "" && operation != "version" {
			roles = append(roles, role)
		}
		version, err = postgres.Admin(ctx, db, operation, roles...)
		version.SQLite = sqlite.SchemaVersion
		result = version
	}
	if err != nil {
		if manifest, ok := result.(pgadmin.Manifest); ok {
			manifest.Verified = false
			if encodeErr := json.NewEncoder(output).Encode(manifest); encodeErr != nil {
				return errors.Join(err, errors.New("cannot emit failed import verification manifest"))
			}
		}
		return err
	}
	if err := json.NewEncoder(output).Encode(result); err != nil {
		return errors.New("cannot write PostgreSQL schema version")
	}
	return nil
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, os.Args[1:], os.Getenv, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
