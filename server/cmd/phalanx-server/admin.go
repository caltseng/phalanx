package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/caltseng/phalanx/server/internal/sqlite"
)

const adminUsage = "usage: phalanx-server initialize|upgrade|backup DESTINATION|restore SOURCE"

// sqliteConflict rejects PostgreSQL settings alongside SQLite storage.
func sqliteConflict(getenv func(string) string) error {
	if getenv("PHALANX_POSTGRES_DSN") != "" || getenv("PHALANX_PG_MAX_CONNECTIONS") != "" {
		return errors.New("PostgreSQL settings conflict with SQLite storage selection")
	}
	return nil
}

// runAdmin performs offline SQLite administration on PHALANX_DB without starting HTTP.
func runAdmin(args []string, getenv func(string) string, output io.Writer) error {
	pathCommand := len(args) == 2 && (args[0] == "backup" || args[0] == "restore")
	if !pathCommand && (len(args) != 1 || (args[0] != "initialize" && args[0] != "upgrade")) {
		return errors.New(adminUsage)
	}
	if storage := getenv("PHALANX_STORAGE"); storage != "" && storage != "sqlite" {
		return errors.New("SQLite administration requires PHALANX_STORAGE=sqlite or unset; run phalanx-postgres for PostgreSQL")
	}
	if err := sqliteConflict(getenv); err != nil {
		return err
	}
	database := getenv("PHALANX_DB")
	if !filepath.IsAbs(database) {
		return errors.New("SQLite administration requires an explicit absolute PHALANX_DB")
	}
	switch args[0] {
	case "backup":
		return sqlite.Snapshot(database, args[1])
	case "restore":
		return sqlite.Snapshot(args[1], database)
	case "upgrade":
		return upgradeExisting(database, output)
	}
	if err := initializeNew(database); err != nil {
		return err
	}
	_, err := fmt.Fprintln(output, "Initialized a new Phalanx database; no HTTP server started.")
	return err
}

// upgradeExisting converts an existing store offline under the server's ownership lock.
func upgradeExisting(database string, output io.Writer) (result error) {
	if info, err := os.Stat(database); err != nil {
		return err
	} else if !info.Mode().IsRegular() {
		return errors.New("Upgrade requires an existing regular Phalanx database file")
	}
	owner, err := sqlite.Lock(database)
	if err != nil {
		return fmt.Errorf("Cannot acquire sole database ownership for upgrade: %w", err)
	}
	defer func() { result = errors.Join(result, owner.Close()) }()
	changed, err := sqlite.Upgrade(database)
	if err != nil {
		return err
	}
	message := "Phalanx database is already current; no HTTP server started."
	if changed {
		message = fmt.Sprintf("Upgraded the Phalanx database to schema %d; no HTTP server started.", sqlite.SchemaVersion)
	}
	_, err = fmt.Fprintln(output, message)
	return err
}

// initializeNew creates the current schema in a new file under the server's ownership lock.
func initializeNew(database string) (result error) {
	if _, err := os.Lstat(database); err == nil {
		return errors.New("Initialization requires a new database; never overwrite existing data")
	}
	if err := os.MkdirAll(filepath.Dir(database), 0700); err != nil {
		return err
	}
	owner, err := sqlite.LockNew(database)
	if err != nil {
		return fmt.Errorf("Cannot acquire sole database ownership for initialization: %w", err)
	}
	defer func() { result = errors.Join(result, owner.Close()) }()
	// Reserve the destination exclusively, including against a concurrent initializer.
	reserved, err := os.OpenFile(database, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			return errors.New("Initialization requires a new database; never overwrite existing data")
		}
		return err
	}
	if err := reserved.Close(); err != nil {
		return err
	}
	return sqlite.Initialize(database)
}
