package httpapi

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestJSONBodyRejectsDecodedNUL(t *testing.T) {
	handler := &Handler{App: fixtureApp(t), Owner: "owner", Runner: "runner"}
	for _, body := range []string{
		`{"id":"nul","remote":"https://example.invalid/a\u0000b"}`,
		`{"id":"nul","remote":"https://example.invalid","extra":{"nested":["a\u0000b"]}}`,
		`{"id":"nul","remote":"https://example.invalid","extra\u0000key":true}`,
	} {
		response := nativeRequest(handler, "POST", "/v1/repositories", "owner", body, "")
		if response.Code != 422 || !strings.Contains(response.Body.String(), "U+0000") {
			t.Fatalf("NUL body accepted: %d %s", response.Code, response.Body.String())
		}
	}
	response := nativeRequest(handler, "POST", "/v1/repositories", "owner",
		`{"id":"literal","remote":"https://example.invalid/\\u0000"}`, "")
	if response.Code != 200 {
		t.Fatal("literal escape rejected", response.Code, response.Body.String())
	}
}

func TestSharedPreamblePreservesValidationOrderAndHeaderScope(t *testing.T) {
	handler := &Handler{App: fixtureApp(t), Owner: "owner", Runner: "runner"}
	emptyKey := ""
	for _, test := range []struct {
		method, path, body string
		key                *string
		want               []string
	}{
		{"POST", "/v1/items", "", nil, []string{"body"}},
		{"POST", "/v1/items", "", &emptyKey, []string{"header.Idempotency-Key", "body"}},
		{"POST", "/v1/items", `{"repository_id":"fixture","goal":"Audit"}`, &emptyKey, []string{"header.Idempotency-Key"}},
		{"PUT", "/v1/items/bad!/title", "", nil, []string{"path.item_id", "header.Idempotency-Key", "body"}},
		{"PUT", "/v1/items/item/title", `{}`, nil, []string{"header.Idempotency-Key", "body.expected_revision", "body.title"}},
		{"POST", "/v1/items/item/executions/execution/reply", "", nil, []string{"header.Idempotency-Key", "body"}},
		{"POST", "/v1/items/item/executions/execution/cancel", "", &emptyKey, []string{"header.Idempotency-Key", "body"}},
		{"POST", "/v1/captains", "", &emptyKey, []string{"header.Idempotency-Key", "body"}},
		{"PUT", "/v1/captains/captain", "", &emptyKey, []string{"body"}},
		{"POST", "/v1/repositories", "", &emptyKey, []string{"body"}},
		{"PUT", "/v1/flags", "", nil, []string{"body"}},
		{"PUT", "/v1/dispatch/settings", "", nil, []string{"body"}},
		{"PUT", "/v1/session-archives", "", nil, []string{"body"}},
		{"POST", "/v1/issue-scout/passes/bad!/page", "", nil, []string{"path.pass_id", "body"}},
	} {
		t.Run(test.method+test.path+test.body, func(t *testing.T) {
			request := httptest.NewRequest(test.method, test.path, strings.NewReader(test.body))
			request.Header.Set("Authorization", "Bearer owner")
			request.Header.Set("Content-Type", "application/json")
			if test.key != nil {
				request.Header.Set("Idempotency-Key", *test.key)
			}
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			var body struct {
				Detail []contract.Issue `json:"detail"`
			}
			if response.Code != 422 || json.Unmarshal(response.Body.Bytes(), &body) != nil {
				t.Fatal(response.Code, response.Body.String())
			}
			var locations []string
			for _, issue := range body.Detail {
				parts := make([]string, len(issue.Loc))
				for i, part := range issue.Loc {
					parts[i] = fmt.Sprint(part)
				}
				locations = append(locations, strings.Join(parts, "."))
			}
			if !reflect.DeepEqual(locations, test.want) {
				t.Fatalf("locations = %v, want %v; %s", locations, test.want, response.Body.String())
			}
		})
	}
	response := nativeRequest(handler, "POST", "/v1/reconcilers/runner/heartbeat", "runner", "", "")
	if response.Code != 200 {
		t.Fatal("optional heartbeat body rejected", response.Code, response.Body.String())
	}
	response = nativeRequest(handler, "POST", "/v1/items", "", "", "")
	if response.Code != 401 {
		t.Fatal("missing body took precedence over authorization", response.Code, response.Body.String())
	}
}

func TestHTTP10ValidationPreservesFramingAndNativeIssues(t *testing.T) {
	server := httptest.NewServer(&Handler{App: fixtureApp(t), Owner: "owner", Runner: "runner"})
	defer server.Close()
	connection, err := net.DialTimeout("tcp", strings.TrimPrefix(server.URL, "http://"), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	if err := connection.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, err := fmt.Fprint(connection, "POST /v1/items HTTP/1.0\r\nHost: localhost\r\n"+
		"Authorization: Bearer owner\r\nContent-Type: application/json\r\n"+
		"Content-Length: 2\r\n\r\n{}"); err != nil {
		t.Fatal(err)
	}
	wire, err := io.ReadAll(connection)
	if err != nil {
		t.Fatal("HTTP/1.0 request did not close the connection", err)
	}
	response, err := http.ReadResponse(bufio.NewReader(bytes.NewReader(wire)), &http.Request{Method: "POST"})
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	data, err := io.ReadAll(response.Body)
	if err != nil {
		t.Fatal(err)
	}
	var body map[string][]map[string]any
	expected := map[string][]map[string]any{"detail": {
		{"loc": []any{"body", "repository_id"}, "msg": "Field required"},
		{"loc": []any{"body", "goal"}, "msg": "Field required"},
	}}
	if response.Proto != "HTTP/1.0" || response.StatusCode != 422 || !response.Close ||
		json.Unmarshal(data, &body) != nil ||
		!reflect.DeepEqual(body, expected) {
		t.Fatal(response.Proto, response.StatusCode, response.Header, string(data))
	}
}

func TestAlternateTrailingSlashPathsDoNotRedirect(t *testing.T) {
	for _, path := range []string{"/health/", "/v1/items/", "/operator"} {
		t.Run(path, func(t *testing.T) {
			response := httptest.NewRecorder()
			(&Handler{}).ServeHTTP(response, httptest.NewRequest("GET", path, nil))
			if response.Code != 404 || response.Header().Get("Location") != "" {
				t.Fatal(response.Code, response.Header(), response.Body.String())
			}
		})
	}
}

func TestRequestBodiesDecodeJSONWithoutEchoingNonJSON(t *testing.T) {
	handler := &Handler{App: fixtureApp(t), Owner: "owner", Runner: "runner"}
	for _, contentType := range []string{"", "application/json", "application/problem+json", "text/plain"} {
		t.Run(contentType, func(t *testing.T) {
			for _, body := range []string{"private non-JSON input", `{}`} {
				request := httptest.NewRequest("POST", "/v1/items", strings.NewReader(body))
				request.Header.Set("Authorization", "Bearer owner")
				request.Header.Set("Content-Type", contentType)
				response := httptest.NewRecorder()
				handler.ServeHTTP(response, request)
				var details struct {
					Detail []struct {
						Loc []string `json:"loc"`
						Msg string   `json:"msg"`
					} `json:"detail"`
				}
				if response.Code != 422 || json.Unmarshal(response.Body.Bytes(), &details) != nil ||
					len(details.Detail) == 0 || strings.Contains(response.Body.String(), "private") {
					t.Fatal(response.Code, response.Body.String())
				}
				want := "Invalid JSON body"
				if body == "{}" {
					want = "Field required"
				}
				if details.Detail[0].Msg != want {
					t.Fatal(response.Body.String())
				}
			}
		})
	}
}

func TestOpenAPIDocumentsNativeValidationIssues(t *testing.T) {
	response := httptest.NewRecorder()
	(&Handler{}).ServeHTTP(response, httptest.NewRequest("GET", "/openapi.json", nil))
	var document struct {
		Components struct {
			Schemas map[string]struct {
				Properties map[string]json.RawMessage `json:"properties"`
				Required   []string                   `json:"required"`
			} `json:"schemas"`
		} `json:"components"`
	}
	if response.Code != 200 || json.Unmarshal(response.Body.Bytes(), &document) != nil {
		t.Fatal(response.Code, response.Body.String())
	}
	schema := document.Components.Schemas["ValidationError"]
	if len(schema.Properties) != 2 || schema.Properties["loc"] == nil || schema.Properties["msg"] == nil ||
		!reflect.DeepEqual(schema.Required, []string{"loc", "msg"}) {
		t.Fatal(schema)
	}
}

func TestValidationDetailsContainOnlyFieldLocationAndMessage(t *testing.T) {
	handler := &Handler{App: fixtureApp(t), Owner: "owner", Runner: "runner"}
	for _, test := range []struct {
		method, path, body string
		loc                []any
	}{
		{"POST", "/v1/items", `{"repository_id":"fixture"}`, []any{"body", "goal"}},
		{"POST", "/v1/items", `{"repository_id":"fixture","goal":""}`, []any{"body", "goal"}},
		{"POST", "/v1/items", `{"repository_id":"fixture","goal":"ok","label":"bad label"}`, []any{"body", "label"}},
		{"POST", "/v1/items", `{"repository_id":"fixture","goal":"ok","dependencies":[{"upstream_id":false}]}`, []any{"body", "dependencies", float64(0), "upstream_id"}},
		{"POST", "/v1/items", `{"goal":}`, []any{"body"}},
		{"POST", "/v1/items", `{} {}`, []any{"body"}},
		{"GET", "/v1/owner/inbox?limit=1_0", "", []any{"query", "limit"}},
		{"GET", "/v1/operator/executions?closed_after=1700000000", "", []any{"query", "closed_after"}},
		{"GET", "/v1/operator/executions?closed_after=2026-11-27T12:34:56%2B24:00", "", []any{"query", "closed_after"}},
		{"GET", "/v1/operator/executions?closed_after=2026-11-27T12:34:56%2B00:60", "", []any{"query", "closed_after"}},
		{"GET", "/v1/operator/executions?closed_after=2026-11-27T1:34:56Z", "", []any{"query", "closed_after"}},
		{"GET", "/v1/operator/executions?closed_after=2026-11-27T12:34:56,123Z", "", []any{"query", "closed_after"}},
	} {
		t.Run(test.path+"/"+test.body, func(t *testing.T) {
			request := httptest.NewRequest(test.method, test.path, strings.NewReader(test.body))
			request.Header.Set("Authorization", "Bearer owner")
			request.Header.Set("Content-Type", "application/json")
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			var body map[string][]map[string]any
			if response.Code != 422 || json.Unmarshal(response.Body.Bytes(), &body) != nil || len(body) != 1 || len(body["detail"]) != 1 {
				t.Fatal(response.Code, response.Body.String())
			}
			issue := body["detail"][0]
			if len(issue) != 2 || !reflect.DeepEqual(issue["loc"], test.loc) || issue["msg"] == "" {
				t.Fatal(issue)
			}
		})
	}
}

func TestHTTPReplaysHistoricalReceiptWithNativeDecodedRequest(t *testing.T) {
	app := fixtureApp(t)
	const digest = "791935e974e970ab8cab68ccceda94588076f93da0e0aa34391e76c9f45e9ac8"
	const snapshot = `{"id":"legacy","note":"\u00e9 <>&","number":1.0}`
	if err := app.Store.Write(context.Background(), func(tx storage.Tx) error {
		return tx.SaveReceipt("intake", "old-receipt", digest, snapshot)
	}); err != nil {
		t.Fatal(err)
	}
	handler := &Handler{App: app, Owner: "owner", Runner: "runner"}
	for range 2 {
		request := httptest.NewRequest("POST", "/v1/items", strings.NewReader(`{"goal":"Legacy","repository_id":"fixture"}`))
		request.Header.Set("Authorization", "Bearer owner")
		request.Header.Set("Content-Type", "application/json")
		request.Header.Set("Idempotency-Key", "old-receipt")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, request)
		if response.Code != 201 || response.Body.String() != snapshot {
			t.Fatal(response.Code, response.Body.String())
		}
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		receipt, err := tx.Receipt("intake", "old-receipt")
		if err == nil && (receipt.Digest != digest || receipt.Response != snapshot) {
			t.Fatal("replay rewrote historical receipt", receipt)
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
}
