package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

type mcpReply struct {
	Result struct {
		ProtocolVersion   string         `json:"protocolVersion"`
		Tools             []mcpListed    `json:"tools"`
		IsError           bool           `json:"isError"`
		StructuredContent map[string]any `json:"structuredContent"`
		Content           []struct {
			Text string `json:"text"`
		} `json:"content"`
	} `json:"result"`
	Error *mcpError `json:"error"`
}

type mcpListed struct {
	Name        string `json:"name"`
	InputSchema struct {
		Properties map[string]any `json:"properties"`
		Required   []string       `json:"required"`
	} `json:"inputSchema"`
}

func (f *intakeFixture) mcp(token, method string, params any) (*httptest.ResponseRecorder, mcpReply) {
	f.t.Helper()
	body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
	response := f.send("POST", "/mcp", token, string(body))
	var reply mcpReply
	if response.Code == 200 {
		if err := json.Unmarshal(response.Body.Bytes(), &reply); err != nil {
			f.t.Fatal(err, response.Body.String())
		}
	}
	return response, reply
}

func (f *intakeFixture) tool(token, name string, arguments map[string]any) mcpReply {
	f.t.Helper()
	response, reply := f.mcp(token, "tools/call", map[string]any{"name": name, "arguments": arguments})
	if response.Code != 200 || reply.Error != nil {
		f.t.Fatalf("%s: status %d: %s", name, response.Code, response.Body)
	}
	return reply
}

func (r mcpReply) text() string {
	if len(r.Result.Content) == 0 {
		return ""
	}
	return r.Result.Content[0].Text
}

type countingMCPStore struct {
	storage.Store
	storage.Tx
	reads, writerLookups int
	writerErr            error
}

func (s *countingMCPStore) Read(_ context.Context, read func(storage.Tx) error) error {
	s.reads++
	return read(s)
}

func (s *countingMCPStore) Writer(string) (storage.Writer, error) {
	s.writerLookups++
	return storage.Writer{ID: "writer", ItemID: "item"}, s.writerErr
}

func (*countingMCPStore) Repositories() ([]storage.Repository, error) {
	return []storage.Repository{}, nil
}

func TestMCPCreateItemReplaysReceiptOnColdHandler(t *testing.T) {
	f := newIntakeFixture(t)
	const token = "ya29.synthetic-access-token"
	create := map[string]any{"repository_id": "fixture", "goal": "Cold receipt", "idempotency_key": "cold-receipt"}
	first := f.tool(token, "createItem", create)
	if first.Result.IsError || first.Result.StructuredContent["id"] == nil {
		t.Fatalf("createItem: %s", first.text())
	}

	store, err := sqlite.Open(f.path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := store.Close(); err != nil {
			t.Error(err)
		}
	})
	f.handler = &Handler{App: application.New(store), Owner: f.handler.Owner, Runner: f.handler.Runner,
		GoogleIntake: &GoogleIntake{ClientID: intakeClient, Allowed: f.intake.Allowed,
			TokenInfoURL: f.server.URL, Client: f.server.Client(), Now: func() time.Time { return f.now }}}
	replayed := f.tool(token, "createItem", create)
	if replayed.Result.IsError || replayed.text() != first.text() || f.verifications() != 2 {
		t.Fatalf("cold replay differed from the first receipt: %s", replayed.text())
	}
	db := testdb.Open(t, f.path)
	var count int
	if err := db.QueryRow("SELECT count(*) FROM transition_history WHERE event='intake'").Scan(&count); err != nil || count != 1 {
		t.Fatalf("intake history count = %d, want 1 (error %v)", count, err)
	}
}

func TestMCPToolWriterLookupPrecedence(t *testing.T) {
	for _, tc := range []struct {
		name                        string
		writerErr                   error
		status, reads, googleChecks int
		body                        string
	}{
		{"verified intake", storage.ErrNotFound, 200, 2, 1,
			`{"id":7,"jsonrpc":"2.0","result":{"content":[{"text":"[]","type":"text"}],"isError":false}}`},
		{"active writer", nil, 403, 1, 0, `{"detail":"This writer token is scoped to another item"}`},
		{"lookup failed", errors.New("store unavailable"), 500, 1, 0, "Internal Server Error"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newIntakeFixture(t)
			store := &countingMCPStore{writerErr: tc.writerErr}
			f.handler.App.Store = store
			response, _ := f.mcp("ya29.synthetic-access-token", "tools/call", map[string]any{"name": "listRepositories"})
			if response.Code != tc.status || response.Body.String() != tc.body {
				t.Errorf("response = %d %q, want %d %q", response.Code, response.Body, tc.status, tc.body)
			}
			if store.writerLookups != 1 || store.reads != tc.reads {
				t.Errorf("got %d writer lookups in %d reads, want 1 in %d", store.writerLookups, store.reads, tc.reads)
			}
			if calls := f.verifications(); calls != tc.googleChecks {
				t.Errorf("Google verification calls = %d, want %d", calls, tc.googleChecks)
			}
		})
	}
}

// The five MCP tools file, read and answer work through the intake routes as the token's email.
func TestMCPToolsFileReadAndAnswerWork(t *testing.T) {
	f := newIntakeFixture(t)
	db := testdb.Open(t, f.path)
	const token = "ya29.synthetic-access-token"
	response, reply := f.mcp(token, "initialize", map[string]any{"protocolVersion": "2025-03-26"})
	if response.Code != 200 || reply.Result.ProtocolVersion != "2025-03-26" {
		t.Fatalf("initialize: %d %s", response.Code, response.Body)
	}
	if code := f.send("POST", "/mcp", token, `{"jsonrpc":"2.0","method":"notifications/initialized"}`).Code; code != 202 {
		t.Fatalf("notification status %d", code)
	}
	_, reply = f.mcp(token, "tools/list", nil)
	tools := map[string]mcpListed{}
	for _, tool := range reply.Result.Tools {
		tools[tool.Name] = tool
	}
	if len(tools) != 5 || tools["createItem"].InputSchema.Properties["goal"] == nil ||
		tools["createItem"].InputSchema.Properties["idempotency_key"] == nil ||
		strings.Join(tools["replyToItem"].InputSchema.Required, ",") != "item_id,execution_id,expected_version,answer" ||
		tools["getOwnerInbox"].InputSchema.Properties["limit"] == nil {
		t.Fatalf("tools %+v", reply.Result.Tools)
	}
	if !strings.Contains(f.tool(token, "listRepositories", nil).text(), "fixture") {
		t.Fatal("listRepositories lacks the fixture repository")
	}
	create := map[string]any{"repository_id": "fixture", "goal": "Filed from ChatGPT", "idempotency_key": "chat-1"}
	created := f.tool(token, "createItem", create)
	retried := f.tool(token, "createItem", create)
	itemID, _ := created.Result.StructuredContent["id"].(string)
	execution, _ := created.Result.StructuredContent["execution"].(map[string]any)
	executionID, _ := execution["id"].(string)
	if created.Result.IsError || executionID == "" || retried.text() != created.text() {
		t.Fatalf("createItem did not file once:\n%s\n%s", created.text(), retried.text())
	}
	if got := f.tool(token, "getItem", map[string]any{"item_id": itemID}); got.Result.IsError || got.Result.StructuredContent["id"] != itemID {
		t.Fatalf("getItem: %s", got.text())
	}
	waitForInput(t, db, executionID, 3)
	if inbox := f.tool(token, "getOwnerInbox", map[string]any{"limit": 10}); !strings.Contains(inbox.text(), executionID) {
		t.Fatalf("inbox lacks the waiting execution: %s", inbox.text())
	}
	answer := map[string]any{"item_id": itemID, "execution_id": executionID, "expected_version": 3, "answer": "Yes"}
	captain := map[string]any{"answered_by": "captain"}
	for key, value := range answer {
		captain[key] = value
	}
	if refused := f.tool(token, "replyToItem", captain); !refused.Result.IsError || !strings.HasPrefix(refused.text(), "HTTP 403") {
		t.Fatalf("captain answer: %s", refused.text())
	}
	first, retry := f.tool(token, "replyToItem", answer), f.tool(token, "replyToItem", answer)
	if first.Result.IsError || retry.text() != first.text() {
		t.Fatalf("reply did not replay:\n%s\n%s", first.text(), retry.text())
	}
	for _, event := range []string{"intake", "reply"} {
		if got := historyActor(t, db, executionID, event); got != "google:owner@example.com" {
			t.Errorf("%s actor %q", event, got)
		}
	}
	if calls := f.verifications(); calls != 1 {
		t.Fatalf("tokeninfo calls %d, want 1 (cached)", calls)
	}
	// Arguments cannot reach other routes or smuggle unknown fields.
	for _, arguments := range []map[string]any{
		{"item_id": itemID + "/executions"},
		{"item_id": itemID + "?x=1"},
		{"item_id": itemID, "extra": true},
		{},
	} {
		if got := f.tool(token, "getItem", arguments); !got.Result.IsError {
			t.Errorf("getItem %v: %s", arguments, got.text())
		}
	}
	if _, reply := f.mcp(token, "tools/call", map[string]any{"name": "cancel"}); reply.Error == nil || reply.Error.Code != -32602 {
		t.Fatalf("unknown tool: %+v", reply)
	}
	if _, reply := f.mcp(token, "resources/list", nil); reply.Error == nil || reply.Error.Code != -32601 {
		t.Fatalf("unknown method: %+v", reply)
	}
}

func TestMCPAuthRefusalsAndMetadata(t *testing.T) {
	f := newIntakeFixture(t)
	const challenge = `Bearer resource_metadata="https://phalanx.example/.well-known/oauth-protected-resource/mcp", scope="openid email"`
	for _, method := range []string{"POST", "GET"} {
		response := f.send(method, "/mcp", "", `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`)
		if response.Code != 401 || response.Header().Get("WWW-Authenticate") != challenge {
			t.Fatalf("%s unauthenticated: %d %q", method, response.Code, response.Header().Get("WWW-Authenticate"))
		}
	}
	f.info["aud"] = "other.apps.googleusercontent.com"
	if response, _ := f.mcp("ya29.foreign", "tools/list", nil); response.Code != 401 || response.Header().Get("WWW-Authenticate") != challenge {
		t.Fatalf("foreign client: %d %q", response.Code, response.Header().Get("WWW-Authenticate"))
	}
	f.info["aud"], f.info["email"] = intakeClient, "stranger@example.com"
	if response, _ := f.mcp("ya29.stranger", "tools/list", nil); response.Code != 403 {
		t.Fatalf("non-allowlisted: %d %s", response.Code, response.Body)
	}
	f.info["email"] = "owner@example.com"
	if response := f.send("GET", "/mcp", "ya29.valid", ""); response.Code != 405 || response.Header().Get("Allow") != "POST" {
		t.Fatalf("GET stream: %d", response.Code)
	}
	if response, reply := f.mcp(f.handler.Owner, "tools/list", nil); response.Code != 200 || len(reply.Result.Tools) != 5 {
		t.Fatalf("owner token: %d %s", response.Code, response.Body)
	}
	for _, path := range []string{"/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"} {
		response := f.send("GET", path, "", "")
		var metadata struct {
			Resource string   `json:"resource"`
			Servers  []string `json:"authorization_servers"`
			Scopes   []string `json:"scopes_supported"`
		}
		json.Unmarshal(response.Body.Bytes(), &metadata)
		if response.Code != 200 || metadata.Resource != "https://phalanx.example/mcp" ||
			strings.Join(metadata.Servers, ",") != "https://accounts.google.com" || strings.Join(metadata.Scopes, " ") != "openid email" {
			t.Fatalf("%s: %d %s", path, response.Code, response.Body)
		}
	}
	f.handler.GoogleIntake = nil
	if code := f.send("GET", "/.well-known/oauth-protected-resource/mcp", "", "").Code; code != 404 {
		t.Fatalf("metadata without intake: %d", code)
	}
	if response := f.send("POST", "/mcp", "", `{}`); response.Code != 401 || response.Header().Get("WWW-Authenticate") != "Bearer" {
		t.Fatalf("disabled intake: %d %q", response.Code, response.Header().Get("WWW-Authenticate"))
	}
}
