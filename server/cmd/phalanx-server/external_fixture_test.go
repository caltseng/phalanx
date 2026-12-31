package main

import (
	"bytes"
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math/big"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/cloudtasks"
	"github.com/caltseng/phalanx/server/internal/httpapi"
)

type fixtureKeys []byte

func (k fixtureKeys) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.Method != http.MethodGet || req.URL.String() != "https://www.googleapis.com/oauth2/v3/certs" {
		return nil, fmt.Errorf("unexpected key request: %s %s", req.Method, req.URL)
	}
	return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header),
		Body: io.NopCloser(bytes.NewReader(k))}, nil
}

type fixtureQueue struct{ block bool }

func (q fixtureQueue) CreateWake(ctx context.Context, wake application.WakeCreation) error {
	if q.block {
		if _, err := fmt.Fprintf(os.Stdout, "fixture blocked wake %s %d\n", wake.Generation, wake.Deadline.Unix()); err != nil {
			return err
		}
		<-ctx.Done()
		return ctx.Err()
	}
	_, err := fmt.Fprintf(os.Stdout, "fixture wake %s %d\n", wake.Generation, wake.Deadline.Unix())
	return err
}

func TestMaintenanceDependencies(t *testing.T) {
	settings := &maintenanceSettings{audience: "https://fixture.run.app", queue: "fixture-queue",
		task: httpapi.GoogleIdentity{Email: "fixture-task"}, auditEpoch: 1}
	prod := (maintenanceDependencies{}).receiver(settings)
	dispatcher, ok := prod.Dispatcher.(*cloudtasks.Dispatcher)
	if !ok || dispatcher.Queue != settings.queue || dispatcher.Target != settings.audience+httpapi.MaintenancePath ||
		dispatcher.Audience != settings.audience || dispatcher.ServiceAccount != settings.task.Email ||
		prod.Keys.Client != nil || prod.Keys.Now != nil || prod.Keys.URL != "" {
		t.Fatal("production defaults no longer use Cloud Tasks and Google's keys")
	}
	now := time.Unix(1_800_000_000, 0)
	client := &http.Client{Transport: fixtureKeys(`{"keys":[]}`)}
	got := (maintenanceDependencies{clock: func() time.Time { return now }, keyClient: client,
		dispatcher: fixtureQueue{}}).receiver(settings)
	if _, ok := got.Dispatcher.(fixtureQueue); !ok || got.Keys.Client != client || !got.Keys.Now().Equal(now) {
		t.Fatal("fixture dependencies not wired into the receiver")
	}
	handler := &httpapi.Handler{Maintenance: got}
	request := httptest.NewRequest(http.MethodPost, httpapi.MaintenancePath, nil)
	request.Header.Set("Authorization", "Bearer invalid")
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	if response.Code != http.StatusUnauthorized {
		t.Fatalf("fixture transport did not retain authentication: HTTP %d", response.Code)
	}
}

func TestWriteExternalFixture(t *testing.T) {
	dir := os.Getenv("PHALANX_EXTERNAL_FIXTURE_OUTPUT")
	if dir == "" {
		t.Skip("only used by the disposable container harness")
	}
	settings, err := configureMaintenance(os.Getenv, true)
	if err != nil || settings == nil {
		t.Fatalf("configure fixture: %v", err)
	}
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	encode := base64.RawURLEncoding.EncodeToString
	jwks := fmt.Sprintf(`{"keys":[{"kid":"fixture","kty":"RSA","alg":"RS256","use":"sig","n":"%s","e":"%s"}]}`,
		encode(key.N.Bytes()), encode(big.NewInt(int64(key.E)).Bytes()))
	if err := os.WriteFile(filepath.Join(dir, "jwks.json"), []byte(jwks), 0644); err != nil {
		t.Fatal(err)
	}
	for name, identity := range map[string]httpapi.GoogleIdentity{"task": settings.task, "scheduler": settings.scheduler} {
		claims, err := json.Marshal(map[string]any{"iss": "https://accounts.google.com", "aud": settings.audience,
			"sub": identity.Subject, "email": identity.Email, "email_verified": true,
			"iat": 1_800_000_000, "exp": 1_800_003_600})
		if err != nil {
			t.Fatal(err)
		}
		input := encode([]byte(`{"alg":"RS256","kid":"fixture"}`)) + "." + encode(claims)
		digest := sha256.Sum256([]byte(input))
		sig, err := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, name+".jwt"), []byte(input+"."+encode(sig)), 0600); err != nil {
			t.Fatal(err)
		}
	}
}

func TestExternalFixtureProcess(t *testing.T) {
	stamp := os.Getenv("PHALANX_EXTERNAL_FIXTURE_CLOCK")
	if stamp == "" {
		t.Skip("only run as PID 1 by the disposable container harness")
	}
	seconds, err := strconv.ParseInt(stamp, 10, 64)
	if err != nil {
		t.Fatal(err)
	}
	jwks, err := os.ReadFile("/fixture-jwks.json")
	if err != nil {
		t.Fatal(err)
	}
	config, err := configure("", 0, "/app/assets", os.LookupEnv)
	if err != nil {
		t.Fatal(err)
	}
	if !config.container || config.maintenance == nil || config.maintenance.auditEpoch <= 0 {
		t.Fatal("fixture requires external maintenance in container mode")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stdout, nil)))
	deps := maintenanceDependencies{clock: func() time.Time { return time.Unix(seconds, 0) },
		keyClient: &http.Client{Transport: fixtureKeys(jwks)},
		dispatcher: fixtureQueue{block: os.Getenv("PHALANX_EXTERNAL_FIXTURE_BLOCK_WAKE") == "1"}}
	if err := serve(ctx, config, deps); err != nil {
		t.Fatal(err)
	}
}
