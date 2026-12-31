package httpapi

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
)

const (
	testAudience = "https://phalanx-abc123-uc.a.run.app"
	testQueue    = "projects/phalanx-prod/locations/us-central1/queues/maintenance"
	testTaskName = "0123456789abcdef0123456789abcdef"
)

var (
	testTask      = GoogleIdentity{Email: "phalanx-wake@phalanx-prod.iam.gserviceaccount.com", Subject: "111111111111111111111"}
	testScheduler = GoogleIdentity{Email: "phalanx-sweep@phalanx-prod.iam.gserviceaccount.com", Subject: "222222222222222222222"}
)

type oidcFixture struct {
	t      *testing.T
	now    time.Time
	keys   *GoogleKeys
	server *httptest.Server

	mu      sync.Mutex
	signers map[string]*rsa.PrivateKey // published keys
	fetches int
	status  int
}

func newOIDCFixture(t *testing.T) *oidcFixture {
	f := &oidcFixture{t: t, now: time.Unix(1_800_000_000, 0), signers: map[string]*rsa.PrivateKey{}, status: 200}
	f.publish("k1")
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.fetches++
		var keys []map[string]string
		for id, signer := range f.signers {
			keys = append(keys, map[string]string{"kid": id, "kty": "RSA", "alg": "RS256", "use": "sig",
				"n": base64.RawURLEncoding.EncodeToString(signer.N.Bytes()),
				"e": base64.RawURLEncoding.EncodeToString(big.NewInt(int64(signer.E)).Bytes())})
		}
		w.Header().Set("Cache-Control", "public, max-age=600")
		w.WriteHeader(f.status)
		json.NewEncoder(w).Encode(map[string]any{"keys": keys})
	}))
	t.Cleanup(f.server.Close)
	f.keys = &GoogleKeys{URL: f.server.URL, Client: f.server.Client(), Now: func() time.Time { return f.now }}
	return f
}

func (f *oidcFixture) count() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.fetches
}

func (f *oidcFixture) setStatus(status int) {
	f.mu.Lock()
	f.status = status
	f.mu.Unlock()
}

func (f *oidcFixture) publish(id string) *rsa.PrivateKey {
	signer, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		f.t.Fatal(err)
	}
	f.mu.Lock()
	f.signers[id] = signer
	f.mu.Unlock()
	return signer
}

func (f *oidcFixture) claims(identity GoogleIdentity) map[string]any {
	return map[string]any{"iss": googleIssuer, "aud": testAudience, "sub": identity.Subject, "email": identity.Email,
		"email_verified": true, "iat": f.now.Unix(), "exp": f.now.Add(time.Hour).Unix()}
}

func (f *oidcFixture) sign(header, claims map[string]any, signer *rsa.PrivateKey) string {
	encode := func(value any) string {
		data, _ := json.Marshal(value)
		return base64.RawURLEncoding.EncodeToString(data)
	}
	input := encode(header) + "." + encode(claims)
	digest := sha256.Sum256([]byte(input))
	signature, err := rsa.SignPKCS1v15(rand.Reader, signer, crypto.SHA256, digest[:])
	if err != nil {
		f.t.Fatal(err)
	}
	return input + "." + base64.RawURLEncoding.EncodeToString(signature)
}

func (f *oidcFixture) token(identity GoogleIdentity, change func(map[string]any)) string {
	claims := f.claims(identity)
	if change != nil {
		change(claims)
	}
	f.mu.Lock()
	signer := f.signers["k1"]
	f.mu.Unlock()
	return f.sign(map[string]any{"alg": "RS256", "kid": "k1", "typ": "JWT"}, claims, signer)
}

func (f *oidcFixture) verify(token string) (int, error) {
	return f.keys.verify(context.Background(), token, testAudience, testTask, testScheduler)
}

func TestGoogleKeysVerifyPinnedIdentities(t *testing.T) {
	f := newOIDCFixture(t)
	if index, err := f.verify(f.token(testTask, nil)); err != nil || index != 0 {
		t.Fatalf("task: %d %v", index, err)
	}
	if index, err := f.verify(f.token(testScheduler, func(c map[string]any) {
		c["iss"], c["aud"], c["email"] = "accounts.google.com", []string{testAudience}, strings.ToUpper(testScheduler.Email)
	})); err != nil || index != 1 {
		t.Fatalf("scheduler: %d %v", index, err)
	}
	other := f.publish("other")
	rejected := map[string]string{
		"wrong audience":     f.token(testTask, func(c map[string]any) { c["aud"] = testAudience + "/internal/maintenance" }),
		"two audiences":      f.token(testTask, func(c map[string]any) { c["aud"] = []string{testAudience, testAudience} }),
		"wrong issuer":       f.token(testTask, func(c map[string]any) { c["iss"] = "https://example.com" }),
		"wrong subject":      f.token(testTask, func(c map[string]any) { c["sub"] = testScheduler.Subject }),
		"wrong email":        f.token(testTask, func(c map[string]any) { c["email"] = "owner@example.com" }),
		"unverified email":   f.token(testTask, func(c map[string]any) { c["email_verified"] = false }),
		"expired":            f.token(testTask, func(c map[string]any) { c["exp"] = f.now.Unix() }),
		"issued in future":   f.token(testTask, func(c map[string]any) { c["iat"] = f.now.Add(2 * time.Minute).Unix() }),
		"not yet valid":      f.token(testTask, func(c map[string]any) { c["nbf"] = f.now.Add(2 * time.Minute).Unix() }),
		"too long lived":     f.token(testTask, func(c map[string]any) { c["exp"] = f.now.Add(3 * time.Hour).Unix() }),
		"missing iat":        f.token(testTask, func(c map[string]any) { delete(c, "iat") }),
		"wrong algorithm":    f.sign(map[string]any{"alg": "RS512", "kid": "k1"}, f.claims(testTask), other),
		"no algorithm":       f.sign(map[string]any{"alg": "none", "kid": "k1"}, f.claims(testTask), other),
		"critical header":    f.sign(map[string]any{"alg": "RS256", "kid": "k1", "crit": []string{"x"}}, f.claims(testTask), other),
		"wrong key":          f.sign(map[string]any{"alg": "RS256", "kid": "k1"}, f.claims(testTask), other),
		"unpublished key ID": f.sign(map[string]any{"alg": "RS256", "kid": "missing"}, f.claims(testTask), other),
		"not a JWT":          strings.Repeat("o", 32),
		"oversized":          strings.Repeat("a", oidcMaxToken+1),
	}
	for name, token := range rejected {
		if index, err := f.verify(token); err == nil || index != -1 {
			t.Errorf("%s: accepted as %d", name, index)
		}
	}
	tampered := f.token(testTask, nil)
	parts := strings.Split(tampered, ".")
	payload, _ := json.Marshal(f.claims(testScheduler))
	parts[1] = base64.RawURLEncoding.EncodeToString(payload)
	if _, err := f.verify(strings.Join(parts, ".")); err == nil {
		t.Fatal("tampered payload verified")
	}
}

func TestGoogleKeysRotationAndFailClosed(t *testing.T) {
	f := newOIDCFixture(t)
	if _, err := f.verify(f.token(testTask, nil)); err != nil {
		t.Fatal(err)
	}
	// A newly published key is fetched on first use, at most once per interval.
	rotated := f.publish("k2")
	token := f.sign(map[string]any{"alg": "RS256", "kid": "k2"}, f.claims(testTask), rotated)
	f.now = f.now.Add(googleKeysRefetch)
	if _, err := f.verify(token); err != nil {
		t.Fatalf("rotated key: %v", err)
	}
	unknown := f.sign(map[string]any{"alg": "RS256", "kid": "k3"}, f.claims(testTask), rotated)
	before := f.count()
	for range 5 {
		if _, err := f.verify(unknown); err == nil {
			t.Fatal("unknown key verified")
		}
	}
	if f.count() != before {
		t.Fatalf("unknown key IDs refetched %d times within the interval", f.count()-before)
	}
	// Once the cache expires, a failed refresh verifies nothing, even known keys.
	f.setStatus(http.StatusServiceUnavailable)
	f.now = f.now.Add(11 * time.Minute)
	if _, err := f.verify(f.token(testTask, nil)); err == nil {
		t.Fatal("expired cache verified after a failed refresh")
	}
	f.setStatus(http.StatusOK)
	f.now = f.now.Add(time.Second)
	if _, err := f.verify(f.token(testTask, func(c map[string]any) {
		c["iat"], c["exp"] = f.now.Unix(), f.now.Add(time.Hour).Unix()
	})); err != nil {
		t.Fatalf("recovered refresh: %v", err)
	}
}

type recordingDispatcher struct{ calls int }

func (d *recordingDispatcher) CreateWake(context.Context, application.WakeCreation) error {
	d.calls++
	return errors.New("unexpected create")
}

func maintenanceFixture(t *testing.T, enabled bool) (*oidcFixture, *Handler) {
	f := newOIDCFixture(t)
	app, _ := fixtureAppDatabase(t)
	handler := &Handler{App: app, Owner: strings.Repeat("o", 32), Runner: strings.Repeat("r", 32)}
	if enabled {
		handler.Maintenance = &MaintenanceReceiver{Audience: testAudience, Queue: testQueue, Task: testTask,
			Scheduler: testScheduler, Keys: f.keys, Dispatcher: &recordingDispatcher{}}
	}
	return f, handler
}

func maintenanceRequest(handler *Handler, method, target, body string, header http.Header) *httptest.ResponseRecorder {
	request := httptest.NewRequest(method, target, strings.NewReader(body))
	for name, values := range header {
		request.Header[name] = values
	}
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	return response
}

func TestMaintenanceReceiverDeniesEverythingButPinnedWakes(t *testing.T) {
	f, handler := maintenanceFixture(t, true)
	path := testAudience + MaintenancePath
	bearer := func(token string) http.Header { return http.Header{"Authorization": {"Bearer " + token}} }
	task := func(token string) http.Header {
		header := bearer(token)
		header.Set("X-CloudTasks-TaskName", testTaskName)
		header.Set("X-CloudTasks-QueueName", "maintenance")
		return header
	}
	with := func(header http.Header, name, value string) http.Header {
		header.Add(name, value)
		return header
	}
	taskToken, schedulerToken := f.token(testTask, nil), f.token(testScheduler, nil)
	cases := []struct {
		name, method, target, body string
		header                     http.Header
		status                     int
	}{
		{"GET", http.MethodGet, path, "", task(taskToken), http.StatusMethodNotAllowed},
		{"no credentials", http.MethodPost, path, "", nil, http.StatusUnauthorized},
		{"owner token", http.MethodPost, path, "", bearer(strings.Repeat("o", 32)), http.StatusUnauthorized},
		{"runner token", http.MethodPost, path, "", bearer(strings.Repeat("r", 32)), http.StatusUnauthorized},
		{"basic scheme", http.MethodPost, path, "", http.Header{"Authorization": {"Basic " + taskToken}}, http.StatusUnauthorized},
		{"two authorizations", http.MethodPost, path, "", with(task(taskToken), "Authorization", "Bearer "+taskToken), http.StatusUnauthorized},
		{"serverless authorization", http.MethodPost, path, "", with(task(taskToken), "X-Serverless-Authorization", "Bearer "+taskToken), http.StatusUnauthorized},
		{"task without task headers", http.MethodPost, path, "", bearer(taskToken), http.StatusUnauthorized},
		{"task with foreign queue", http.MethodPost, path, "", func() http.Header {
			header := task(taskToken)
			header.Set("X-CloudTasks-QueueName", "other")
			return header
		}(), http.StatusUnauthorized},
		{"task with invalid name", http.MethodPost, path, "", func() http.Header {
			header := task(taskToken)
			header.Set("X-CloudTasks-TaskName", "../../ffffffffffffffffffffffffffffffff")
			return header
		}(), http.StatusUnauthorized},
		{"task with two names", http.MethodPost, path, "", with(task(taskToken), "X-CloudTasks-TaskName", testTaskName), http.StatusUnauthorized},
		{"scheduler with spoofed task headers", http.MethodPost, path, "", task(schedulerToken), http.StatusUnauthorized},
		{"scheduler with retry header", http.MethodPost, path, "", with(bearer(schedulerToken), "X-CloudTasks-TaskRetryCount", "0"), http.StatusUnauthorized},
		{"body", http.MethodPost, path, "{}", task(taskToken), http.StatusBadRequest},
		{"query", http.MethodPost, path + "?generation=" + testTaskName, "", task(taskToken), http.StatusBadRequest},
	}
	for _, c := range cases {
		response := maintenanceRequest(handler, c.method, c.target, c.body, c.header)
		if response.Code != c.status {
			t.Errorf("%s: %d %s", c.name, response.Code, response.Body.String())
		}
		if strings.Contains(response.Body.String(), "eyJ") {
			t.Errorf("%s: token echoed", c.name)
		}
	}
	if calls := handler.Maintenance.Dispatcher.(*recordingDispatcher).calls; calls != 0 {
		t.Fatalf("denied requests created %d wakes", calls)
	}
	// Authenticated wakes reach storage; SQLite has no wake row, so it is retryable.
	for name, header := range map[string]http.Header{"task": task(taskToken), "scheduler": bearer(schedulerToken)} {
		if response := maintenanceRequest(handler, http.MethodPost, path, "", header); response.Code != http.StatusServiceUnavailable ||
			response.Header().Get("Retry-After") != "1" {
			t.Errorf("%s: %d", name, response.Code)
		}
	}
	// Shutting down admits nothing.
	admission, stop := context.WithCancel(context.Background())
	stop()
	handler.Admission = admission
	if response := maintenanceRequest(handler, http.MethodPost, path, "", task(taskToken)); response.Code != http.StatusServiceUnavailable {
		t.Fatalf("admission closed: %d", response.Code)
	}
}

func TestMaintenanceReceiverIsUnreachableWhenDisabledOrThroughMCP(t *testing.T) {
	f, handler := maintenanceFixture(t, false)
	header := http.Header{"Authorization": {"Bearer " + f.token(testScheduler, nil)}}
	if response := maintenanceRequest(handler, http.MethodPost, testAudience+MaintenancePath, "", header); response.Code != http.StatusNotFound {
		t.Fatalf("disabled receiver: %d", response.Code)
	}
	_, handler = maintenanceFixture(t, true)
	for _, path := range []string{MaintenancePath + "/", MaintenancePath + "x", "/internal", "/mcp" + MaintenancePath} {
		if response := maintenanceRequest(handler, http.MethodPost, testAudience+path, "", header); response.Code == http.StatusNoContent ||
			response.Code == http.StatusServiceUnavailable {
			t.Errorf("%s reached the receiver: %d", path, response.Code)
		}
	}
	if calls := handler.Maintenance.Dispatcher.(*recordingDispatcher).calls; calls != 0 {
		t.Fatalf("unexpected wakes: %d", calls)
	}
}
