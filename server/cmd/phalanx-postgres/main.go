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
	"syscall"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres"
)

func run(ctx context.Context, args []string, getenv func(string) string, output io.Writer) error {
	if len(args) != 1 || (args[0] != "initialize" && args[0] != "migrate" && args[0] != "version") {
		return errors.New("usage: phalanx-postgres initialize|migrate|version; configure PHALANX_POSTGRES_DSN explicitly")
	}
	if getenv("PHALANX_DB") != "" {
		return errors.New("PostgreSQL administration refuses simultaneously configured PHALANX_DB")
	}
	if storage := getenv("PHALANX_STORAGE"); storage != "" && storage != "postgres" {
		return errors.New("PostgreSQL administration requires PHALANX_STORAGE=postgres or unset")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	db, err := postgres.OpenAdmin(ctx, getenv("PHALANX_POSTGRES_DSN"))
	if err != nil {
		return err
	}
	defer db.Close()
	result, err := postgres.Admin(ctx, db, args[0])
	if err != nil {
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
