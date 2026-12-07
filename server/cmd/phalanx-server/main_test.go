package main

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/httpapi"
)

func TestConfigurationPreservesExplicitSettingsAndRefusesUnsafeStartup(t *testing.T) {
	assets := t.TempDir()
	for _, name := range []string{"operator-board.html", "operator-board.js", "operator-board.css",
		"operator-helpers.js", "operator-http.js", "operator-markdown.js", "operator-shell.js", "phalanx-brand.svg"} {
		if err := os.WriteFile(filepath.Join(assets, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	env := map[string]string{"PHALANX_DB": filepath.Join(t.TempDir(), "current.sqlite3"),
		"PHALANX_OWNER_TOKEN": strings.Repeat("o", 32), "PHALANX_RUNNER_TOKEN": strings.Repeat("r", 32),
		"PHALANX_HOME": t.TempDir(), "PHALANX_LOCAL_BOARD": "1"}
	canonical, err := resolveExistingHome(env["PHALANX_HOME"])
	if err != nil {
		t.Fatal(err)
	}
	config, err := configure("::1", 8765, assets, func(key string) (string, bool) { value, ok := env[key]; return value, ok })
	if err != nil || config.database != env["PHALANX_DB"] || config.home == nil ||
		*config.home != canonical || !config.localBoard || config.port != 8765 {
		t.Fatalf("Configuration changed explicit settings: %+v, %v", config, err)
	}
	for _, test := range []struct{ key, value string }{
		{"PHALANX_DB", "relative.sqlite3"}, {"PHALANX_OWNER_TOKEN", "secret"},
		{"PHALANX_RUNNER_TOKEN", env["PHALANX_OWNER_TOKEN"]}, {"PHALANX_LOCAL_BOARD", "true"},
	} {
		t.Run(test.key, func(t *testing.T) {
			values := make(map[string]string)
			for key, value := range env {
				values[key] = value
			}
			values[test.key] = test.value
			if _, err := configure("127.0.0.1", 8765, assets, func(key string) (string, bool) { value, ok := values[key]; return value, ok }); err == nil {
				t.Fatal("Unsafe settings accepted")
			}
		})
	}
	if _, err := configure("0.0.0.0", 8765, assets, func(key string) (string, bool) { value, ok := env[key]; return value, ok }); err == nil {
		t.Fatal("Changed service exposure accepted")
	}
	if _, err := configure("127.0.0.1", 8765, t.TempDir(), func(key string) (string, bool) { value, ok := env[key]; return value, ok }); err == nil {
		t.Fatal("Missing packaged Scribe accepted")
	}
}

func TestGoogleSignInIsOptionalAndValidated(t *testing.T) {
	valid := map[string]string{"PHALANX_GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
		"PHALANX_GOOGLE_CLIENT_SECRET":  "client-secret",
		"PHALANX_GOOGLE_REDIRECT_URL":   "https://phalanx.example/operator/auth/google/callback",
		"PHALANX_GOOGLE_ALLOWED_EMAILS": " Owner@Example.com=AbC123, second@example.com ,",
		"PHALANX_SESSION_SECRET":        strings.Repeat("s", 32)}
	owner, runner := strings.Repeat("o", 32), strings.Repeat("r", 32)
	token := regexp.MustCompile(`^[A-Za-z0-9_-]{32,}$`)
	run := func(values map[string]string) (*httpapi.GoogleSignIn, error) {
		return configureGoogle(func(key string) string { return values[key] }, token, owner, runner)
	}
	if google, err := run(map[string]string{}); google != nil || err != nil {
		t.Fatalf("Unconfigured sign-in enabled: %v %v", google, err)
	}
	google, err := run(valid)
	if err != nil || !google.Allowed["owner@example.com"] || !google.Allowed["second@example.com"] || len(google.Allowed) != 2 ||
		len(google.Subjects) != 1 || google.Subjects["owner@example.com"] != "AbC123" ||
		google.RedirectURL != valid["PHALANX_GOOGLE_REDIRECT_URL"] {
		t.Fatalf("Valid sign-in refused or changed: %+v %v", google, err)
	}
	loopback := map[string]string{}
	for key, value := range valid {
		loopback[key] = value
	}
	loopback["PHALANX_GOOGLE_REDIRECT_URL"] = "http://127.0.0.1:8765/operator/auth/google/callback"
	if _, err := run(loopback); err != nil {
		t.Fatalf("Loopback redirect refused: %v", err)
	}
	viewing := map[string]string{"PHALANX_GOOGLE_VIEWER_EMAILS": " Viewer@Example.com=V1, reader@example.com"}
	for key, value := range valid {
		viewing[key] = value
	}
	if google, err := run(viewing); err != nil || len(google.Viewers) != 2 || !google.Viewers["viewer@example.com"] ||
		!google.Viewers["reader@example.com"] || google.Subjects["viewer@example.com"] != "V1" || len(google.Allowed) != 2 {
		t.Fatalf("Viewer allowlist refused or changed: %+v %v", google, err)
	}
	if google, err := run(map[string]string{"PHALANX_GOOGLE_VIEWER_EMAILS": "viewer@example.com"}); err == nil {
		t.Fatalf("Viewer allowlist accepted without Google sign-in: %+v", google)
	}
	for _, test := range []struct{ key, value string }{
		{"PHALANX_GOOGLE_VIEWER_EMAILS", "viewer"},
		{"PHALANX_GOOGLE_VIEWER_EMAILS", "viewer@example.com="},
		{"PHALANX_GOOGLE_VIEWER_EMAILS", "OWNER@example.com"},
		{"PHALANX_GOOGLE_CLIENT_SECRET", ""},
		{"PHALANX_GOOGLE_REDIRECT_URL", "http://phalanx.example/operator/auth/google/callback"},
		{"PHALANX_GOOGLE_REDIRECT_URL", "https://phalanx.example/elsewhere"},
		{"PHALANX_GOOGLE_REDIRECT_URL", "https://phalanx.example/operator/auth/google/callback?next=x"},
		{"PHALANX_GOOGLE_ALLOWED_EMAILS", ","},
		{"PHALANX_GOOGLE_ALLOWED_EMAILS", "owner"},
		{"PHALANX_GOOGLE_ALLOWED_EMAILS", "owner@example.com="},
		{"PHALANX_GOOGLE_ALLOWED_EMAILS", "owner@example.com=1 2"},
		{"PHALANX_SESSION_SECRET", "short"},
		{"PHALANX_SESSION_SECRET", owner},
	} {
		t.Run(test.key+"="+test.value, func(t *testing.T) {
			values := map[string]string{}
			for key, value := range valid {
				values[key] = value
			}
			values[test.key] = test.value
			if google, err := run(values); err == nil {
				t.Fatalf("Unsafe sign-in settings accepted: %+v", google)
			}
		})
	}
}

func TestGoogleIntakeIsOptionalAndValidated(t *testing.T) {
	run := func(values map[string]string) (*httpapi.GoogleIntake, error) {
		return configureGoogleIntake(func(key string) string { return values[key] })
	}
	if intake, err := run(map[string]string{}); intake != nil || err != nil {
		t.Fatalf("Unconfigured intake enabled: %v %v", intake, err)
	}
	intake, err := run(map[string]string{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "gpt.apps.googleusercontent.com",
		"PHALANX_GOOGLE_INTAKE_EMAILS": " Owner@Example.com=AbC123, second@example.com"})
	if err != nil || intake.ClientID != "gpt.apps.googleusercontent.com" || len(intake.Allowed) != 2 ||
		!intake.Allowed["owner@example.com"] || intake.Subjects["owner@example.com"] != "AbC123" {
		t.Fatalf("Valid intake refused or changed: %+v %v", intake, err)
	}
	for _, values := range []map[string]string{
		{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "gpt.apps.googleusercontent.com"},
		{"PHALANX_GOOGLE_INTAKE_EMAILS": "owner@example.com"},
		{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "a b", "PHALANX_GOOGLE_INTAKE_EMAILS": "owner@example.com"},
		{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "a,b", "PHALANX_GOOGLE_INTAKE_EMAILS": "owner@example.com"},
		{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "gpt", "PHALANX_GOOGLE_INTAKE_EMAILS": "owner"},
		{"PHALANX_GOOGLE_INTAKE_CLIENT_ID": "gpt", "PHALANX_GOOGLE_INTAKE_EMAILS": " , "},
	} {
		if intake, err := run(values); err == nil {
			t.Errorf("Unsafe intake settings accepted %v: %+v", values, intake)
		}
	}
}
