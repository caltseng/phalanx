// Package pgtest provides disposable fixtures for PostgreSQL acceptance tests.
package pgtest

import (
	"context"
	"crypto/rand"
	"database/sql"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

const dsnEnv = "PHALANX_TEST_POSTGRES_DSN"

func Required() bool {
	return os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") == "1"
}

// Database uses the caller's connector and diagnostics to avoid importing the
// postgres package from its own in-package tests.
func Database(t *testing.T, open func(context.Context, string) (*sql.DB, error), diagnostic func(string, error) error) (*sql.DB, string) {
	t.Helper()
	dsn := os.Getenv(dsnEnv)
	if dsn == "" {
		if Required() {
			t.Fatal("PHALANX_TEST_POSTGRES_DSN required for real PostgreSQL acceptance")
		}
		t.Skip("real PostgreSQL fixture requires explicit PHALANX_TEST_POSTGRES_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	control, err := open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { control.Close() })
	var fsync string
	if err := control.QueryRowContext(ctx, "SHOW fsync").Scan(&fsync); err != nil || fsync != "on" {
		t.Fatal("PostgreSQL acceptance requires production fsync", diagnostic("inspect durability", err))
	}
	name := fmt.Sprintf("phalanx_pg02_test_%d", time.Now().UnixNano())
	if _, err := control.ExecContext(ctx, `CREATE DATABASE "`+name+`" TEMPLATE template0 ENCODING 'UTF8'`); err != nil {
		t.Fatal(diagnostic("create disposable test database", err))
	}
	t.Cleanup(func() {
		if _, err := control.Exec(`DROP DATABASE "` + name + `" WITH (FORCE)`); err != nil {
			t.Error(diagnostic("drop disposable test database", err))
		}
	})
	uri, err := url.Parse(dsn)
	if err != nil {
		t.Fatal("invalid fixture URL")
	}
	uri.Path = "/" + name
	db, err := open(ctx, uri.String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	return db, uri.String()
}

func RequireOwnedCluster(t *testing.T) string {
	t.Helper()
	bin := os.Getenv("PHALANX_PG_BIN")
	required := Required()
	if bin == "" && required {
		t.Fatal("explicit disposable PostgreSQL tools required")
	}
	if bin == "" || (os.Getenv(dsnEnv) == "" && !required) {
		t.Skip("owned PostgreSQL acceptance cluster not selected")
	}
	return bin
}

type Cluster struct {
	Password string
	Port     int
}

func (c Cluster) URL(user, secret string) *url.URL {
	return &url.URL{Scheme: "postgres", User: url.UserPassword(user, secret),
		Host: fmt.Sprintf("127.0.0.1:%d", c.Port), Path: "/postgres", RawQuery: "sslmode=disable"}
}

// StartCluster creates a loopback-only SCRAM cluster. Configure may write files
// into its data directory and return extra postgresql.conf settings.
func StartCluster(t *testing.T, bin, user string, maxConnections int, socket string, configure func(data string) string) Cluster {
	t.Helper()
	root := t.TempDir()
	password := make([]byte, 32)
	if _, err := rand.Read(password); err != nil {
		t.Fatal(err)
	}
	cluster := Cluster{Password: fmt.Sprintf("%x", password)}
	data, pw := filepath.Join(root, "data"), filepath.Join(root, "password")
	if err := os.WriteFile(pw, []byte(cluster.Password), 0600); err != nil {
		t.Fatal(err)
	}
	env := append(os.Environ(), "PGPASSFILE="+os.DevNull)
	redact := []string{cluster.Password}
	if output, err := Tool(t, bin, env, redact, "initdb", "-D", data, "-U", user, "--pwfile", pw,
		"--auth-host=scram-sha-256", "--auth-local=scram-sha-256", "--encoding=UTF8", "--locale=C"); err != nil {
		t.Fatal("synthetic cluster initialization failed", err, output)
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cluster.Port = listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	config := fmt.Sprintf("\nlisten_addresses='127.0.0.1'\nport=%d\nmax_connections=%d\nunix_socket_directories='%s'\n",
		cluster.Port, maxConnections, strings.ReplaceAll(socket, "'", "''"))
	if configure != nil {
		config += configure(data)
	}
	file, err := os.OpenFile(filepath.Join(data, "postgresql.conf"), os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	_, writeErr := file.WriteString(config)
	if err := errors.Join(writeErr, file.Close()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if output, err := Tool(t, bin, env, redact, "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"); err != nil {
			t.Error("synthetic cluster stop failed", err, output)
		}
	})
	if output, err := Tool(t, bin, env, redact, "pg_ctl", "-D", data, "-l", filepath.Join(root, "postgres.log"), "-w", "start"); err != nil {
		t.Fatal("synthetic cluster start failed", err, output)
	}
	return cluster
}

// Tool runs a PostgreSQL tool and returns redacted output.
func Tool(t *testing.T, bin string, env, redact []string, name string, args ...string) (string, error) {
	t.Helper()
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	log := filepath.Join(t.TempDir(), "tool.log")
	file, err := os.OpenFile(log, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(ctx, filepath.Join(bin, name), args...)
	cmd.Env = env
	cmd.Stdout, cmd.Stderr = file, file
	runErr := cmd.Run()
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	output := string(raw)
	for _, secret := range redact {
		output = strings.ReplaceAll(output, secret, "[redacted]")
	}
	if strings.Contains(output, "SCRAM-SHA-256$") {
		output = "[output withheld: contains a password verifier]"
	}
	return output, runErr
}
