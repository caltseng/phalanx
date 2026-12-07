package httpapi

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/testdb"
)

const intakeClient = "gpt.apps.googleusercontent.com"

type intakeFixture struct {
	t       *testing.T
	handler *Handler
	intake  *GoogleIntake
	server  *httptest.Server
	now     time.Time
	path    string // the fixture SQLite database

	mu     sync.Mutex
	calls  int
	status int
	info   map[string]any
	form   url.Values
	query  string
}

func newIntakeFixture(t *testing.T) *intakeFixture {
	f := &intakeFixture{t: t, now: time.Unix(1_800_000_000, 0), status: 200}
	f.info = map[string]any{"aud": intakeClient, "azp": intakeClient, "sub": "110169484474386276334",
		"email": "Owner@Example.com", "email_verified": "true", "exp": strconv.FormatInt(f.now.Add(time.Hour).Unix(), 10),
		"scope": "openid https://www.googleapis.com/auth/userinfo.email"}
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.calls++
		f.query = r.URL.RawQuery
		r.ParseForm()
		f.form = r.PostForm
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(f.status)
		json.NewEncoder(w).Encode(f.info)
	}))
	t.Cleanup(f.server.Close)
	f.intake = &GoogleIntake{ClientID: intakeClient, Allowed: map[string]bool{"owner@example.com": true},
		TokenInfoURL: f.server.URL, Client: f.server.Client(), Now: func() time.Time { return f.now }}
	app, path := fixtureAppDatabase(t)
	f.path = path
	f.handler = &Handler{App: app, Owner: strings.Repeat("o", 32), Runner: strings.Repeat("r", 32), GoogleIntake: f.intake}
	return f
}

func (f *intakeFixture) send(method, path, token, body string) *httptest.ResponseRecorder {
	f.t.Helper()
	request := httptest.NewRequest(method, "https://phalanx.example"+path, strings.NewReader(body))
	if body != "" {
		request.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		request.Header.Set("Authorization", "Bearer "+token)
	}
	response := httptest.NewRecorder()
	f.handler.ServeHTTP(response, request)
	return response
}

func (f *intakeFixture) verifications() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls
}

// A verified, allowlisted Google token files, reads and answers work as its email.
func TestGoogleIntakeTokenFilesReadsAndAnswersWork(t *testing.T) {
	f := newIntakeFixture(t)
	db := testdb.Open(t, f.path)
	const token = "ya29.synthetic-access-token"
	expect := func(response *httptest.ResponseRecorder, code int) {
		t.Helper()
		if response.Code != code {
			t.Fatalf("status %d, want %d: %s", response.Code, code, response.Body)
		}
	}
	expect(f.send("GET", "/v1/repositories", token, ""), 200)
	created := f.send("POST", "/v1/items", token, `{"repository_id":"fixture","goal":"Filed from ChatGPT","target":"checked_in"}`)
	expect(created, 201)
	var item struct {
		ID        string `json:"id"`
		Execution struct {
			ID string `json:"id"`
		} `json:"execution"`
	}
	if err := json.Unmarshal(created.Body.Bytes(), &item); err != nil || item.Execution.ID == "" {
		t.Fatal(err, created.Body.String())
	}
	expect(f.send("GET", "/v1/items/"+item.ID, token, ""), 200)
	waitForInput(t, db, item.Execution.ID, 3)
	inbox := f.send("GET", "/v1/owner/inbox", token, "")
	expect(inbox, 200)
	if !strings.Contains(inbox.Body.String(), item.Execution.ID) {
		t.Fatalf("inbox lacks the waiting execution: %s", inbox.Body)
	}
	// No Idempotency-Key header: GPT Actions cannot send one, so an identical retry replays.
	reply := "/v1/items/" + item.ID + "/executions/" + item.Execution.ID + "/reply"
	expect(f.send("POST", reply, token, `{"expected_version":3,"answer":"Yes","answered_by":"captain"}`), 403)
	first := f.send("POST", reply, token, `{"expected_version":3,"answer":"Yes"}`)
	expect(first, 200)
	retry := f.send("POST", reply, token, `{"expected_version":3,"answer":"Yes"}`)
	expect(retry, 200)
	if retry.Body.String() != first.Body.String() {
		t.Fatalf("retried reply did not replay:\n%s\n%s", first.Body, retry.Body)
	}
	for _, event := range []string{"intake", "reply"} {
		if got := historyActor(t, db, item.Execution.ID, event); got != "google:owner@example.com" {
			t.Errorf("%s actor %q", event, got)
		}
	}
	if calls := f.verifications(); calls != 1 {
		t.Fatalf("tokeninfo calls %d, want 1 (cached)", calls)
	}
	if f.form.Get("access_token") != token || f.query != "" {
		t.Fatalf("token not sent in the POST body only: form %v query %q", f.form, f.query)
	}
	// The cached grant expires and the allowlist is rechecked on every use.
	f.now = f.now.Add(intakeGrantTTL)
	expect(f.send("GET", "/v1/repositories", token, ""), 200)
	if calls := f.verifications(); calls != 2 {
		t.Fatalf("tokeninfo calls %d after grant expiry, want 2", calls)
	}
	delete(f.intake.Allowed, "owner@example.com")
	expect(f.send("GET", "/v1/repositories", token, ""), 403)
	// Existing machine tokens are unchanged.
	expect(f.send("GET", "/v1/owner/status", f.handler.Owner, ""), 200)
}

func TestGoogleIntakeTokenRejections(t *testing.T) {
	tests := []struct {
		name   string
		change func(f *intakeFixture)
		code   int
	}{
		{"wrong audience", func(f *intakeFixture) { f.info["aud"] = "other.apps.googleusercontent.com" }, 401},
		{"wrong authorized party", func(f *intakeFixture) { f.info["azp"] = "other.apps.googleusercontent.com" }, 401},
		{"unverified email", func(f *intakeFixture) { f.info["email_verified"] = "false" }, 403},
		{"missing email", func(f *intakeFixture) { delete(f.info, "email") }, 403},
		{"unknown email", func(f *intakeFixture) { f.info["email"] = "stranger@example.com" }, 403},
		{"pinned subject mismatch", func(f *intakeFixture) { f.intake.Subjects = map[string]string{"owner@example.com": "1"} }, 403},
		{"invalid token", func(f *intakeFixture) { f.status, f.info = 400, map[string]any{"error": "invalid_token"} }, 401},
		{"expired token", func(f *intakeFixture) { f.info["exp"] = strconv.FormatInt(f.now.Add(-time.Second).Unix(), 10) }, 401},
		{"Google outage", func(f *intakeFixture) { f.status = 503 }, 503},
		{"Google rate limit", func(f *intakeFixture) { f.status = 429 }, 503},
		{"Google unreachable", func(f *intakeFixture) { f.server.Close() }, 503},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f := newIntakeFixture(t)
			tt.change(f)
			for attempt := 0; attempt < 2; attempt++ {
				response := f.send("GET", "/v1/owner/inbox", "ya29.rejected", "")
				if response.Code != tt.code {
					t.Fatalf("status %d, want %d: %s", response.Code, tt.code, response.Body)
				}
				body := response.Body.String()
				for _, secret := range []string{"ya29", "example.com", "googleusercontent", "aud", "email"} {
					if strings.Contains(strings.ToLower(body), secret) {
						t.Fatalf("refusal leaks %q: %s", secret, body)
					}
				}
			}
			// Refusals are cached briefly; outages are never cached.
			want := 1
			if tt.code == 503 {
				want = 2
				if tt.name == "Google unreachable" {
					want = 0
				}
			}
			if calls := f.verifications(); calls != want {
				t.Fatalf("tokeninfo calls %d, want %d", calls, want)
			}
		})
	}
}

// Google tokens reach only the intake routes; elsewhere they are unknown bearers and never
// trigger verification. Intake is off unless configured.
func TestGoogleIntakeTokenStaysInScope(t *testing.T) {
	f := newIntakeFixture(t)
	id := strings.Repeat("a", 32)
	for _, request := range []struct{ method, path, body string }{
		{"GET", "/v1/owner/status", ""},
		{"POST", "/v1/repositories", `{}`},
		{"GET", "/v1/items/" + id + "/executions", ""},
		{"PATCH", "/v1/items/" + id + "/executions/" + id, `{}`},
		{"POST", "/v1/items/" + id + "/executions/" + id + "/cancel", `{}`},
		{"PUT", "/v1/dispatch/settings", `{}`},
		{"GET", "/v1/operator/overview", ""},
		{"GET", "/v1/writer", ""},
		{"POST", "/operator/api/items", `{}`},
		{"GET", "/operator/api/repositories", ""},
	} {
		if code := f.send(request.method, request.path, "ya29.valid", request.body).Code; code != 401 {
			t.Errorf("%s %s: status %d, want 401", request.method, request.path, code)
		}
	}
	if calls := f.verifications(); calls != 0 {
		t.Fatalf("out-of-scope routes called tokeninfo %d times", calls)
	}
	f.handler.GoogleIntake = nil
	if code := f.send("GET", "/v1/owner/inbox", "ya29.valid", "").Code; code != 401 || f.verifications() != 0 {
		t.Fatalf("disabled intake: status %d, calls %d", code, f.verifications())
	}
}

func TestChatGPTOpenAPIPublishesTheIntakeSubset(t *testing.T) {
	handler := &Handler{}
	request := httptest.NewRequest("GET", "https://phalanx.example/openapi-chatgpt.json", nil)
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	if response.Code != 200 {
		t.Fatalf("status %d", response.Code)
	}
	var document struct {
		Servers []struct {
			URL string `json:"url"`
		} `json:"servers"`
		Paths      map[string]map[string]map[string]any `json:"paths"`
		Components struct {
			Schemas map[string]any `json:"schemas"`
		} `json:"components"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &document); err != nil {
		t.Fatal(err)
	}
	if len(document.Servers) != 1 || document.Servers[0].URL != "https://phalanx.example" {
		t.Fatalf("servers %+v", document.Servers)
	}
	ids := map[string]string{}
	for path, methods := range document.Paths {
		for method, operation := range methods {
			id, _ := operation["operationId"].(string)
			ids[id] = strings.ToUpper(method) + " " + path
			description, _ := operation["description"].(string)
			if description == "" || len(description) > 300 {
				t.Errorf("%s description length %d", id, len(description))
			}
			parameters, _ := json.Marshal(operation["parameters"])
			if strings.Contains(string(parameters), `"header"`) || operation["security"] != nil {
				t.Errorf("%s keeps header parameters or security", id)
			}
			target, _ := match(strings.NewReplacer("{item_id}", "item", "{execution_id}", "execution").Replace(path), strings.ToUpper(method))
			if target.routeSpec == nil || !target.has(intakeScope) {
				t.Errorf("%s is not an intake-scope route", id)
			}
		}
	}
	want := map[string]string{
		"listRepositories": "GET /v1/repositories", "createItem": "POST /v1/items",
		"getItem": "GET /v1/items/{item_id}", "getOwnerInbox": "GET /v1/owner/inbox",
		"replyToItem": "POST /v1/items/{item_id}/executions/{execution_id}/reply",
	}
	if len(ids) != len(want) {
		t.Fatalf("operations %v", ids)
	}
	for id, operation := range want {
		if ids[id] != operation {
			t.Errorf("%s = %q, want %q", id, ids[id], operation)
		}
	}
	for _, schema := range []string{"Intake", "Reply", "Target", "HTTPValidationError"} {
		if document.Components.Schemas[schema] == nil {
			t.Errorf("schema %s missing", schema)
		}
	}
	if document.Components.Schemas["phalanx__intake_models__Registration"] != nil {
		t.Error("unreferenced schemas included")
	}
}
