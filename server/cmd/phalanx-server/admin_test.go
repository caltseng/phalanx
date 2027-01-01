package main

import (
	"bytes"
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

func adminEnv(values map[string]string) func(string) string {
	return func(key string) string { return values[key] }
}

func readPragmas(t *testing.T, path string) (appID, version int, rows []string) {
	t.Helper()
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := db.QueryRow("PRAGMA application_id").Scan(&appID); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
		t.Fatal(err)
	}
	var tables int
	if err := db.QueryRow("SELECT count(*) FROM sqlite_schema WHERE name = 'sample'").Scan(&tables); err != nil {
		t.Fatal(err)
	}
	if tables == 1 {
		result, err := db.Query("SELECT value FROM sample ORDER BY rowid")
		if err != nil {
			t.Fatal(err)
		}
		defer result.Close()
		for result.Next() {
			var value string
			if err := result.Scan(&value); err != nil {
				t.Fatal(err)
			}
			rows = append(rows, value)
		}
	}
	return appID, version, rows
}

func TestAdminUpgradesSchema26UnderTheServiceLock(t *testing.T) {
	path, db := testdb.NewFromSchema(t, testdb.SchemaAt(t, 26))
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	env := adminEnv(map[string]string{"PHALANX_DB": path})
	owner, err := sqlite.Lock(path)
	if err != nil {
		t.Fatal(err)
	}
	var output bytes.Buffer
	if err := runAdmin([]string{"upgrade"}, env, &output); err == nil {
		t.Fatal("upgrade ran while another process owned the store")
	}
	if err := owner.Close(); err != nil {
		t.Fatal(err)
	}
	if _, version, _ := readPragmas(t, path); version != sqlite.OldestUpgradableVersion {
		t.Fatal("refused upgrade changed the store", version)
	}
	for _, want := range []string{"Upgraded the Phalanx database to schema 33", "already current"} {
		output.Reset()
		if err := runAdmin([]string{"upgrade"}, env, &output); err != nil || !strings.Contains(output.String(), want) {
			t.Fatal("upgrade receipt", output.String(), err)
		}
	}
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal("server refused upgraded store", err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}
	upgraded, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer upgraded.Close()
	var recorded string
	if err := upgraded.QueryRow("SELECT group_concat(version) FROM (SELECT version FROM " + sqlite.AdditiveTable + " ORDER BY version)").Scan(&recorded); err != nil || recorded != "27,28,29,30,31,32,33" {
		t.Fatal("additive upgrades not recorded", recorded, err)
	}
	identity, err := sqlite.SchemaIdentity(context.Background(), upgraded)
	if err != nil {
		t.Fatal(err)
	}
	_, freshDB := testdb.NewFromSchema(t, sqlite.Schema())
	if want, err := sqlite.SchemaIdentity(context.Background(), freshDB); err != nil || identity != want {
		t.Fatal("additive upgrade records changed the schema identity", err)
	}
	// A build of schema N keeps serving a store whose newer versions are all
	// recorded additive upgrades, and still refuses undeclared or gapped ones.
	ahead := sqlite.SchemaVersion + 1
	for _, step := range []struct {
		sql   string
		serve bool
	}{
		{fmt.Sprintf("PRAGMA user_version=%d", ahead), false},
		{fmt.Sprintf("INSERT INTO %s VALUES (%d)", sqlite.AdditiveTable, ahead), true},
		{fmt.Sprintf("PRAGMA user_version=%d", ahead+1), false},
		{fmt.Sprintf("INSERT INTO %s VALUES (%d)", sqlite.AdditiveTable, ahead+1), true},
		{fmt.Sprintf("DELETE FROM %s WHERE version=%d", sqlite.AdditiveTable, ahead), false},
	} {
		if _, err := upgraded.Exec(step.sql); err != nil {
			t.Fatal(err)
		}
		store, err := sqlite.Open(path)
		if (err == nil) != step.serve {
			t.Fatal("additive store acceptance after", step.sql, err)
		}
		if err == nil {
			if err := store.Close(); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := runAdmin([]string{"upgrade"}, adminEnv(map[string]string{"PHALANX_DB": path + ".missing"}), &output); err == nil {
		t.Fatal("upgrade created a missing store")
	}
}

func TestAdminInitializesOnlyNewStores(t *testing.T) {
	path := filepath.Join(t.TempDir(), "db", "new.sqlite3")
	env := adminEnv(map[string]string{"PHALANX_DB": path})
	var output bytes.Buffer
	if err := runAdmin([]string{"initialize"}, env, &output); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(output.String(), "no HTTP server started") {
		t.Fatal("missing initialization receipt", output.String())
	}
	if appID, version, _ := readPragmas(t, path); appID != sqlite.ApplicationID || version != sqlite.SchemaVersion {
		t.Fatal("initialized identity", appID, version)
	}
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal("server refused initialized store", err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}
	before, _ := os.ReadFile(path)
	if err := runAdmin([]string{"initialize"}, env, &output); err == nil || !strings.Contains(err.Error(), "new database") {
		t.Fatal("initialize replaced an existing store", err)
	}
	if after, _ := os.ReadFile(path); !bytes.Equal(before, after) {
		t.Fatal("refused initialization changed the store")
	}
	if err := os.WriteFile(path, []byte("not an empty database"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := runAdmin([]string{"initialize"}, env, &output); err == nil {
		t.Fatal("initialize accepted a foreign file")
	}
}

func TestAdminRequiresExplicitPathSoleOwnershipAndSQLite(t *testing.T) {
	for _, selected := range []string{"", "relative.sqlite3"} {
		if err := runAdmin([]string{"initialize"}, adminEnv(map[string]string{"PHALANX_DB": selected}), &bytes.Buffer{}); err == nil ||
			!strings.Contains(err.Error(), "explicit absolute") {
			t.Fatal("accepted implicit database", selected, err)
		}
	}
	path := filepath.Join(t.TempDir(), "new.sqlite3")
	owner, err := sqlite.LockNew(path)
	if err != nil {
		t.Fatal(err)
	}
	err = runAdmin([]string{"initialize"}, adminEnv(map[string]string{"PHALANX_DB": path}), &bytes.Buffer{})
	owner.Close()
	if err == nil || !strings.Contains(err.Error(), "sole database ownership") {
		t.Fatal("initialized without ownership", err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("refused initialization created the database", err)
	}
	for _, values := range []map[string]string{
		{"PHALANX_STORAGE": "postgres"}, {"PHALANX_POSTGRES_DSN": "postgres://x"}, {"PHALANX_PG_MAX_CONNECTIONS": "4"},
	} {
		values["PHALANX_DB"] = path
		if err := runAdmin([]string{"initialize"}, adminEnv(values), &bytes.Buffer{}); err == nil {
			t.Fatal("SQLite administration accepted PostgreSQL settings", values)
		}
	}
	for _, args := range [][]string{nil, {"initialize", "extra"}, {"backup"}, {"migrate"}} {
		if err := runAdmin(args, adminEnv(map[string]string{"PHALANX_DB": path}), &bytes.Buffer{}); err == nil {
			t.Fatal("accepted invalid command", args)
		}
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("refused administration created the database", err)
	}
}

func TestAdminBackupAndRestoreNeverOverwrite(t *testing.T) {
	directory := t.TempDir()
	live := filepath.Join(directory, "live.sqlite3")
	saved := filepath.Join(directory, "backup.sqlite3")
	restored := filepath.Join(directory, "restored.sqlite3")
	if err := runAdmin([]string{"initialize"}, adminEnv(map[string]string{"PHALANX_DB": live}), &bytes.Buffer{}); err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite", live)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec("CREATE TABLE sample (value TEXT); INSERT INTO sample VALUES ('durable')"); err != nil {
		t.Fatal(err)
	}
	if err := runAdmin([]string{"backup", saved}, adminEnv(map[string]string{"PHALANX_DB": live}), &bytes.Buffer{}); err != nil {
		t.Fatal(err)
	}
	if err := runAdmin([]string{"backup", saved}, adminEnv(map[string]string{"PHALANX_DB": live}), &bytes.Buffer{}); err == nil {
		t.Fatal("backup overwrote an existing file")
	}
	if _, err := db.Exec("INSERT INTO sample VALUES ('after snapshot')"); err != nil {
		t.Fatal(err)
	}
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	if err := runAdmin([]string{"restore", saved}, adminEnv(map[string]string{"PHALANX_DB": restored}), &bytes.Buffer{}); err != nil {
		t.Fatal(err)
	}
	if err := runAdmin([]string{"restore", saved}, adminEnv(map[string]string{"PHALANX_DB": live}), &bytes.Buffer{}); err == nil {
		t.Fatal("restore overwrote an existing database")
	}
	for path, want := range map[string]string{live: "durable,after snapshot", restored: "durable"} {
		appID, version, rows := readPragmas(t, path)
		if appID != sqlite.ApplicationID || version != sqlite.SchemaVersion || strings.Join(rows, ",") != want {
			t.Fatal("snapshot changed data or identity", path, appID, version, rows)
		}
	}
	entries, err := os.ReadDir(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".phalanx-copy-") {
			t.Fatal("snapshot left staging behind", entry.Name())
		}
	}
	foreign := filepath.Join(directory, "foreign.sqlite3")
	other, err := sql.Open("sqlite", foreign)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := other.Exec("CREATE TABLE other (value TEXT)"); err != nil {
		t.Fatal(err)
	}
	other.Close()
	if err := runAdmin([]string{"restore", foreign}, adminEnv(map[string]string{"PHALANX_DB": filepath.Join(directory, "x.sqlite3")}), &bytes.Buffer{}); err == nil {
		t.Fatal("restored a foreign database")
	}
}
