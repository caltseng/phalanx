package main

import (
	"context"
	"errors"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestContainerConfigurationIsExplicit(t *testing.T) {
	assets := t.TempDir()
	for _, name := range []string{"operator-board.html", "operator-board.js", "operator-board.css",
		"operator-helpers.js", "operator-http.js", "operator-markdown.js", "operator-shell.js", "phalanx-brand.svg"} {
		if err := os.WriteFile(filepath.Join(assets, name), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, test := range []struct {
		name, mode, storage, host, portEnv, board string
		port, wantPort                            int
		present                                   bool
	}{
		{name: "default container port", mode: "container", storage: "postgres", wantPort: 8080},
		{name: "explicit container port", mode: "container", storage: "postgres", present: true, portEnv: "8091", wantPort: 8091},
		{name: "local preserved", storage: "postgres", host: "::1", port: 8765, board: "1", wantPort: 8765},
		{name: "SQLite refused", mode: "container", storage: "sqlite"},
		{name: "host conflict", mode: "container", storage: "postgres", host: "127.0.0.1"},
		{name: "port conflict", mode: "container", storage: "postgres", port: 8080},
		{name: "board refused", mode: "container", storage: "postgres", board: "1"},
		{name: "unknown mode", mode: "cloud", storage: "postgres"},
		{name: "empty port", mode: "container", storage: "postgres", present: true},
		{name: "zero port", mode: "container", storage: "postgres", present: true, portEnv: "0"},
		{name: "large port", mode: "container", storage: "postgres", present: true, portEnv: "65536"},
		{name: "signed port", mode: "container", storage: "postgres", present: true, portEnv: "+8080"},
		{name: "space port", mode: "container", storage: "postgres", present: true, portEnv: " 8080"},
		{name: "fractional port", mode: "container", storage: "postgres", present: true, portEnv: "8.0"},
		{name: "overflow port", mode: "container", storage: "postgres", present: true, portEnv: strings.Repeat("9", 30)},
	} {
		t.Run(test.name, func(t *testing.T) {
			env := map[string]string{
				"PHALANX_LISTEN_MODE": test.mode, "PHALANX_STORAGE": test.storage,
				"PHALANX_OWNER_TOKEN": strings.Repeat("o", 32), "PHALANX_RUNNER_TOKEN": strings.Repeat("r", 32),
				"PHALANX_LOCAL_BOARD": test.board,
			}
			if test.storage == "postgres" {
				env["PHALANX_POSTGRES_DSN"] = "postgres://fixture@127.0.0.1/disposable?sslmode=disable"
			} else {
				env["PHALANX_DB"] = filepath.Join(t.TempDir(), "unused.sqlite3")
			}
			if test.present {
				env["PORT"] = test.portEnv
			}
			config, err := configure(test.host, test.port, assets, func(key string) (string, bool) { v, ok := env[key]; return v, ok })
			if test.wantPort == 0 {
				if err == nil {
					t.Fatal("unsafe container configuration accepted")
				}
			} else if err != nil || config.port != test.wantPort ||
				(test.mode == "container" && (config.host != "0.0.0.0" || !config.container || config.localBoard)) {
				t.Fatal("listen profile not preserved", err)
			}
		})
	}
}

func TestContainerShutdownCancelsServiceWorkAtEightSeconds(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	operations, cancel := context.WithCancel(context.Background())
	defer cancel()
	entered, finished := make(chan struct{}), make(chan struct{})
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-operations.Done()
		close(finished)
	})}
	go server.Serve(listener)
	go func() {
		response, err := http.Get("http://" + listener.Addr().String())
		if err == nil {
			response.Body.Close()
		}
	}()
	<-entered
	jobsDone := make(chan struct{})
	go func() { <-operations.Done(); close(jobsDone) }()
	start := time.Now()
	err = shutdownContainer(server, jobsDone, cancel)
	elapsed := time.Since(start)
	if !errors.Is(err, context.DeadlineExceeded) || elapsed < 8*time.Second || elapsed >= 9*time.Second {
		t.Fatal("container drain bound", elapsed, err)
	}
	select {
	case <-finished:
	case <-time.After(time.Second):
		t.Fatal("service-owned callback survived cancellation")
	}
}
