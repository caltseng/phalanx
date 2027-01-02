package testdb

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/sqlite"
)

func ddlDigest(t *testing.T, db *sql.DB) string {
	t.Helper()
	rows, err := db.Query("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	ddl := make([][4]*string, 0)
	for rows.Next() {
		var row [4]*string
		if err := rows.Scan(&row[0], &row[1], &row[2], &row[3]); err != nil {
			t.Fatal(err)
		}
		ddl = append(ddl, row)
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	var encoded bytes.Buffer
	encoder := json.NewEncoder(&encoded)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(ddl); err != nil {
		t.Fatal(err)
	}
	return fmt.Sprintf("%x", sha256.Sum256(bytes.TrimSuffix(encoded.Bytes(), []byte("\n"))))
}

func TestGoldenSchema(t *testing.T) {
	// SHA-256 of compact JSON schema.ddl in the golden-fresh corpus, including
	// implicit indexes, SQL whitespace and NULL SQL values. Derived fixtures
	// must reproduce the released schemas exactly.
	for _, fixture := range []struct {
		ddl     string
		golden  string
		version int64
	}{
		{SchemaAt(t, 32), "39af50718e2353806027be9e68e1aea18ec0b78e41fabf74512e58732125c9a6", 32},
		{SchemaAt(t, 31), "2cff0c9a44ff064ed41a89be1f1609d4685a16f6c7a081e35de02fa6b4d7fbfe", 31},
		{SchemaAt(t, 30), "03345e7bd5f00845d99b80b92d5daf328cf288dfe5f4ab009d2d683f6749781e", 30},
		{SchemaAt(t, 29), "b3fffdb48c8796c4044124017b4f435a4903f804a5b26c611dc961c440667924", 29},
		{SchemaAt(t, 28), "dd86c58528cd03f744352df9645def213d9afd0fab2fb1cfe0733c391cead32f", 28},
		{SchemaAt(t, 27), "248e92318aab7cd911f5778753adb7a99b196766fbc0cc50c371b5cf87aa6da7", 27},
		{SchemaAt(t, 26), "c8dd5872e18dad37d74f800028922a439814365bcc2fee6d4f3f8fa5c5f4e288", 26},
	} {
		_, db := NewFromSchema(t, fixture.ddl)
		if got := ddlDigest(t, db); got != fixture.golden {
			t.Fatalf("embedded DDL digest %s, want golden schema %s", got, fixture.golden)
		}
		for pragma, want := range map[string]any{
			"application_id": int64(1346915416),
			"user_version":   fixture.version,
			"journal_mode":   "delete",
		} {
			var got any
			if err := db.QueryRow("PRAGMA " + pragma).Scan(&got); err != nil {
				t.Fatal(err)
			}
			if got != want {
				t.Fatalf("%s = %v, want %v", pragma, got, want)
			}
		}
	}
}

func TestUpgradeFromReleasedSchemasMatchesCurrentSchema(t *testing.T) {
	for version := sqlite.OldestUpgradableVersion; version < sqlite.SchemaVersion; version++ {
		upgradeMatchesCurrent(t, SchemaAt(t, version))
	}
}

func TestReverseAddedColumn(t *testing.T) {
	const previous = "CREATE TABLE target(id INTEGER PRIMARY KEY, label TEXT);"
	_, db := NewFromSchema(t, previous)
	const alter = "target ADD COLUMN extra TEXT DEFAULT 'new';"
	if _, err := db.Exec("ALTER TABLE " + alter); err != nil {
		t.Fatal(err)
	}
	var current string
	if err := db.QueryRow("SELECT sql FROM sqlite_schema WHERE name='target'").Scan(&current); err != nil {
		t.Fatal(err)
	}
	ddl := "CREATE TABLE target_archive(id INTEGER, extra TEXT DEFAULT 'new');\n\n" + current + ";\n"
	_, restored := reverseAddedColumn(t, ddl, alter)
	if restored != previous {
		t.Fatalf("restored DDL %q, want %q", restored, previous)
	}
}

func upgradeMatchesCurrent(t *testing.T, ddl string) {
	t.Helper()
	path, old := NewFromSchema(t, ddl)
	if _, err := old.Exec("INSERT INTO dispatch_settings VALUES (1, 1, 7, 3)"); err != nil {
		t.Fatal(err)
	}
	if err := old.Close(); err != nil {
		t.Fatal(err)
	}
	for _, want := range []bool{true, false} {
		changed, err := sqlite.Upgrade(path)
		if err != nil || changed != want {
			t.Fatalf("upgrade changed=%v err=%v, want changed=%v", changed, err, want)
		}
	}
	db := Open(t, path)
	// Upgrades also record additive versions, which a fresh store never needs.
	var recorded int
	if err := db.QueryRow("SELECT count(*) FROM "+sqlite.AdditiveTable+" WHERE version=?", sqlite.SchemaVersion).Scan(&recorded); err != nil || recorded != 1 {
		t.Fatal("additive upgrade not recorded", recorded, err)
	}
	if _, err := db.Exec("DROP TABLE " + sqlite.AdditiveTable); err != nil {
		t.Fatal(err)
	}
	_, current := New(t)
	if got, want := ddlDigest(t, db), ddlDigest(t, current); got != want {
		t.Fatalf("upgraded DDL %s differs from current %s", got, want)
	}
	var version int
	var paused, total int
	if err := db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != sqlite.SchemaVersion {
		t.Fatal("upgraded version", version, err)
	}
	if err := db.QueryRow("SELECT paused,max_writers FROM dispatch_settings").Scan(&paused, &total); err != nil || paused != 1 || total != 7 {
		t.Fatal("upgrade changed existing rows", paused, total, err)
	}
}

func TestUpgradeRefusesUnknownVersions(t *testing.T) {
	path, db := NewFromSchema(t, SchemaAt(t, 26))
	if _, err := db.Exec("PRAGMA user_version=25"); err != nil {
		t.Fatal(err)
	}
	if _, err := sqlite.Upgrade(path); err == nil {
		t.Fatal("schema25 store upgraded")
	}
	// A schema26 variant such as retained-26 must import at 26, never upgrade.
	if _, err := db.Exec("PRAGMA user_version=26; ALTER TABLE dispatch_settings ADD COLUMN aging_seconds INTEGER"); err != nil {
		t.Fatal(err)
	}
	if _, err := sqlite.Upgrade(path); err == nil || !strings.Contains(err.Error(), "canonical schema26") {
		t.Fatal("non-canonical schema26 store upgraded", err)
	}
	var version, pauses int
	if err := db.QueryRow("PRAGMA user_version").Scan(&version); err != nil || version != 26 {
		t.Fatal("refused upgrade changed version", version, err)
	}
	if err := db.QueryRow("SELECT count(*) FROM sqlite_schema WHERE name IN ('dispatch_pauses','provider_quotas')").Scan(&pauses); err != nil || pauses != 0 {
		t.Fatal("refused upgrade left partial DDL", pauses, err)
	}
	// A drifted schema28 store must import, never upgrade, and stays untouched.
	path, db = NewFromSchema(t, SchemaAt(t, 28))
	if _, err := db.Exec("CREATE INDEX drift ON dispatch_pauses(reason)"); err != nil {
		t.Fatal(err)
	}
	if _, err := sqlite.Upgrade(path); err == nil || !strings.Contains(err.Error(), "canonical schema28") {
		t.Fatal("non-canonical schema28 store upgraded", err)
	}
	if err := db.QueryRow("SELECT count(*) FROM sqlite_schema WHERE name='provider_quotas'").Scan(&pauses); err != nil || pauses != 0 {
		t.Fatal("refused schema28 upgrade left partial DDL", pauses, err)
	}
}
