package sqlite

import (
	"os"
	"path/filepath"
	"testing"
)

func TestInitializeRefusesForeignOldAndFutureStores(t *testing.T) {
	directory := t.TempDir()
	for name, setup := range map[string]string{
		"foreign": "CREATE TABLE other (value TEXT)",
		"old":     "PRAGMA application_id=1346915416; PRAGMA user_version=1",
		"future":  "PRAGMA application_id=1346915416; PRAGMA user_version=999",
	} {
		path := filepath.Join(directory, name+".sqlite3")
		db := openDatabase(t, path)
		if _, err := db.Exec(setup); err != nil {
			t.Fatal(err)
		}
		db.Close()
		before, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if err := Initialize(path); err == nil {
			t.Fatal("initialized an unsupported store", name)
		}
		if after, _ := os.ReadFile(path); string(after) != string(before) {
			t.Fatal("refused initialization changed the store", name)
		}
	}
	path, db := newDatabase(t)
	db.Close()
	if err := Initialize(path); err != nil {
		t.Fatal("current store was not accepted unchanged", err)
	}
	fresh := filepath.Join(directory, "fresh", "new.sqlite3")
	if _, err := Lock(fresh); err == nil {
		t.Fatal("locked a missing database")
	}
	if _, err := os.Stat(filepath.Dir(fresh)); !os.IsNotExist(err) {
		t.Fatal("failed lock created state", err)
	}
	missing := filepath.Join(directory, "missing.sqlite3")
	if _, err := Lock(missing); err == nil {
		t.Fatal("locked a missing database")
	}
	if _, err := os.Stat(missing + ".service.lock"); !os.IsNotExist(err) {
		t.Fatal("failed lock left a lock file", err)
	}
	if err := Initialize(fresh); err != nil {
		t.Fatal(err)
	}
	var rows int
	if err := openDatabase(t, fresh).QueryRow(`SELECT (SELECT count(*) FROM issue_scout_settings) +
		(SELECT count(*) FROM dispatch_settings) + (SELECT count(*) FROM operator_change) +
		(SELECT count(*) FROM dependency_audit)`).Scan(&rows); err != nil || rows != 4 {
		t.Fatal("new store lacks its singleton rows", rows, err)
	}
	store, err := Open(fresh)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}
}
