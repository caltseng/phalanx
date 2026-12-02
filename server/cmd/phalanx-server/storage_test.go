package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestExplicitStorageSelectionAndConnectionCaps(t *testing.T) {
	assets := t.TempDir()
	for _, name := range []string{"operator-board.html", "operator-board.js", "operator-board.css",
		"operator-helpers.js", "operator-http.js", "operator-markdown.js", "operator-shell.js", "phalanx-brand.svg"} {
		if err := os.WriteFile(filepath.Join(assets, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	const secret = "never-echo-this-password"
	base := map[string]string{
		"PHALANX_STORAGE":      "postgres",
		"PHALANX_POSTGRES_DSN": "postgres://fixture:" + secret + "@127.0.0.1/disposable?sslmode=disable",
		"PHALANX_OWNER_TOKEN":  strings.Repeat("o", 32),
		"PHALANX_RUNNER_TOKEN": strings.Repeat("r", 32),
	}
	for _, test := range []struct {
		name        string
		change      map[string]string
		remove      []string
		wantBackend string
		wantCap     int
	}{
		{"postgres default cap", nil, nil, "postgres", 8},
		{"explicit positive cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": "1"}, nil, "postgres", 1},
		{"sqlite default", map[string]string{"PHALANX_DB": filepath.Join(t.TempDir(), "existing.sqlite3")}, []string{"PHALANX_STORAGE", "PHALANX_POSTGRES_DSN"}, "sqlite", 8},
		{"implicit postgres forbidden", nil, []string{"PHALANX_STORAGE"}, "", 0},
		{"missing DSN", nil, []string{"PHALANX_POSTGRES_DSN"}, "", 0},
		{"both stores", map[string]string{"PHALANX_DB": filepath.Join(t.TempDir(), "existing.sqlite3")}, nil, "", 0},
		{"unknown backend", map[string]string{"PHALANX_STORAGE": "other"}, nil, "", 0},
		{"zero cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": "0"}, nil, "", 0},
		{"negative cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": "-1"}, nil, "", 0},
		{"fractional cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": "1.5"}, nil, "", 0},
		{"empty cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": ""}, nil, "", 0},
		{"overflow cap", map[string]string{"PHALANX_PG_MAX_CONNECTIONS": strings.Repeat("9", 30)}, nil, "", 0},
		{"sqlite cap conflict", map[string]string{"PHALANX_STORAGE": "sqlite", "PHALANX_DB": filepath.Join(t.TempDir(), "existing.sqlite3"), "PHALANX_PG_MAX_CONNECTIONS": "8"}, []string{"PHALANX_POSTGRES_DSN"}, "", 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			env := make(map[string]string)
			for key, value := range base {
				env[key] = value
			}
			for key, value := range test.change {
				env[key] = value
			}
			for _, key := range test.remove {
				delete(env, key)
			}
			config, err := configure("127.0.0.1", 8765, assets, func(key string) (string, bool) { value, ok := env[key]; return value, ok })
			if test.wantBackend == "" {
				if err == nil {
					t.Fatal("conflicting storage selection accepted")
				}
				if strings.Contains(err.Error(), secret) {
					t.Fatal("configuration diagnostic exposed DSN")
				}
			} else if err != nil || config.storage != test.wantBackend || config.pgMaxConnections != test.wantCap {
				t.Fatal("explicit selection/cap not retained", err)
			}
		})
	}
}
