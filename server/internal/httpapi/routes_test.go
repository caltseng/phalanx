package httpapi

import (
	"bytes"
	"encoding/json"
	"flag"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strings"
	"testing"
)

var roleMatrix = []struct {
	endpoints, allowed, refusal string
}{
	{`
GET /
HEAD /
GET /favicon.ico
HEAD /favicon.ico
GET /health
GET /operator/
GET /operator/queue
GET /operator/history
GET /operator/auth/session
GET /operator/auth/google/start
GET /operator/auth/google/callback
POST /operator/auth/signout
GET /operator/items/{itemID}
GET /operator/executions/{executionID}
GET /operator/assets/app.js
HEAD /operator/assets/app.js
GET /openapi.json
HEAD /openapi.json
GET /docs
HEAD /docs
GET /docs/oauth2-redirect
HEAD /docs/oauth2-redirect
GET /redoc
HEAD /redoc
GET /.well-known/oauth-protected-resource
GET /.well-known/oauth-protected-resource/mcp`, "owner runner writer local viewer intake", ""},
	{`
GET /v1/owner/inbox
POST /mcp
GET /mcp
POST /v1/items
POST /v1/items/{itemID}/executions/{executionID}/reply`, "owner intake", "Owner token required"},
	{`
GET /v1/owner/status
POST /v1/captains/{captainID}/remove
POST /v1/handoffs
PUT /v1/issue-scout/settings
PUT /v1/dispatch/settings
POST /v1/merge-authorizations
POST /v1/merge-authorizations/withdraw
POST /v1/repositories
POST /v1/issue-scout/issues/{repositoryID}/{number}/decision
GET /v1/items/{itemID}/title
PUT /v1/items/{itemID}/title
PATCH /v1/items/{itemID}/executions/{executionID}
POST /v1/items/{itemID}/executions/{executionID}/cancel
POST /v1/items/{itemID}/executions/{executionID}/close-failure
POST /v1/items/{itemID}/executions/{executionID}/retry-finalization
POST /v1/items/{itemID}/executions/{executionID}/rerun`, "owner", "Owner token required"},
	{`
GET /v1/runner/status
GET /v1/issue-closure-discovery
GET /v1/repositories/{repositoryID}/issue-closures
POST /v1/items/{itemID}/executions/{executionID}/github-observation
POST /v1/items/{itemID}/executions/{executionID}/quarantine-soak
POST /v1/items/{itemID}/executions/{executionID}/issue-closure
POST /v1/items/{itemID}/executions/{executionID}/local-checks
POST /v1/items/{itemID}/executions/{executionID}/host-merge
POST /v1/reconcilers/{runnerID}/heartbeat`, "runner", "Runner token required"},
	{`
POST /v1/writer/attempt
GET /v1/writer
POST /v1/writer/progress
POST /v1/writer/capacity
POST /v1/writer/review
POST /v1/writer/pre-merge
POST /v1/writer/merge-request
POST /v1/writer/usage
POST /v1/items/{itemID}/executions/{executionID}/result
POST /v1/items/{itemID}/executions/{executionID}/stop-confirmed`, "writer", "Writer token required"},
	{`
POST /v1/issue-scout/claim
PUT /v1/flags
POST /v1/flags/clear
GET /v1/muster/status
GET /v1/merge-authorizations
POST /v1/captains
GET /v1/session-archives
PUT /v1/session-archives
POST /v1/issue-scout/passes/{passID}/page
POST /v1/issue-scout/passes/{passID}/candidates
POST /v1/issue-scout/passes/{passID}/failure
POST /v1/items/{itemID}/captain-actions
POST /v1/items/{itemID}/executions/{executionID}/hold
POST /v1/items/{itemID}/executions/{executionID}/external-delivery
POST /v1/items/{itemID}/executions/{executionID}/flag-review
POST /v1/items/{itemID}/executions/{executionID}/writer
PATCH /v1/items/{itemID}/executions/{executionID}/writer
POST /v1/items/{itemID}/executions/{executionID}/writer/withdraw
POST /v1/items/{itemID}/executions/{executionID}/writers/{writerID}/usage
DELETE /v1/reconcilers/{runnerID}
PUT /v1/captains/{captainID}
GET /v1/captains/{captainID}/briefing
PUT /v1/captains/{captainID}/briefing
POST /v1/captains/{captainID}/briefing/ack
PUT /v1/captains/{captainID}/reinforcement
PUT /v1/captains/{captainID}/quota
POST /v1/captains/{captainID}/retire`, "owner runner", "Owner or runner token required"},
	{`
GET /operator/api/repositories
POST /operator/api/items
POST /operator/api/items/{itemID}/executions/{executionID}/retry-finalization
GET /operator/api/dispatch/settings
PUT /operator/api/dispatch/settings
PUT /operator/api/issue-scout/settings
POST /operator/api/issue-scout/{repositoryID}/{number}/decision`, "owner local", "Owner token required"},
	{`
GET /v1/issue-scout
GET /v1/issue-scout/imports
GET /v1/flags
GET /v1/operator/executions
GET /v1/operator/execution-pages
GET /v1/operator/deployment-candidates
GET /v1/operator/overview
GET /v1/operator/pickup-links
GET /v1/dispatch/settings
GET /v1/captains
GET /v1/captains/current
GET /v1/operator/items/{itemID}
GET /v1/operator/groups/{label}
GET /v1/operator/executions/{executionID}/timeline
GET /v1/items/{itemID}/executions/{executionID}/report
GET /v1/captains/{captainID}`, "owner runner writer local viewer", ""},
	{`
GET /v1/repositories
GET /v1/items/{itemID}`, "owner runner writer intake", ""},
	{`
GET /v1/items/{itemID}/executions
GET /v1/items/{itemID}/executions/{executionID}/timeline
GET /v1/items/{itemID}/executions/{executionID}/drafts/{revision}`, "owner runner writer", ""},
}

func TestRouteRoleMatrix(t *testing.T) {
	covered := map[*routeSpec]bool{}
	for _, tt := range roleMatrix {
		fields := strings.Fields(tt.endpoints)
		for i := 0; i < len(fields); i += 2 {
			method, path := fields[i], samplePath(fields[i+1])
			t.Run(method+" "+path, func(t *testing.T) {
				target, _ := match(path, method)
				if target.routeSpec == nil {
					t.Fatal("route missing")
				}
				covered[target.routeSpec] = true
				for _, role := range strings.Fields("owner runner writer local viewer intake") {
					// Local identity is only available to explicitly opted-in routes.
					if role == "local" && target.policy != public && !target.policy.localAuthority() {
						continue
					}
					request := httptest.NewRequest(method, "http://localhost"+path, nil)
					request.Header.Set("Origin", "http://localhost")
					q := requestState{route: target, role: role}
					want := tt.refusal
					if role == "viewer" {
						want = "Read-only viewer access"
					}
					if role == "intake" {
						want = "Intake-only access"
					}
					if strings.Contains(" "+tt.allowed+" ", " "+role+" ") {
						want = ""
					}
					if got := q.refusal(request); got != want {
						t.Errorf("%s: refusal %q, want %q", role, got, want)
					}
				}
			})
		}
	}
	for i := range routes {
		if !covered[&routes[i]] {
			t.Errorf("role matrix missing %s %s", routes[i].method, routes[i].pattern)
		}
	}
}

// HTML pages, static assets and the documentation itself are deliberately
// outside the JSON contract; docs/api.md lists the same set.
var undocumentedRoutes = strings.Fields(`
GET / HEAD /
GET /favicon.ico HEAD /favicon.ico
GET /operator/ GET /operator/queue GET /operator/history
GET /operator/items/{itemID} GET /operator/executions/{executionID}
GET /operator/assets/{asset...} HEAD /operator/assets/{asset...}
GET /openapi.json HEAD /openapi.json GET /docs HEAD /docs
GET /docs/oauth2-redirect HEAD /docs/oauth2-redirect GET /redoc HEAD /redoc
GET /.well-known/oauth-protected-resource
GET /.well-known/oauth-protected-resource/mcp
POST /mcp GET /mcp`)

func TestOpenAPIListsEveryContractRoute(t *testing.T) {
	content, err := contractDocumentation.ReadFile("contract-docs/openapi.json")
	if err != nil {
		t.Fatal(err)
	}
	var document struct {
		Paths map[string]map[string]json.RawMessage `json:"paths"`
	}
	if err := json.Unmarshal(content, &document); err != nil {
		t.Fatal(err)
	}
	omitted := map[string]bool{}
	for i := 0; i < len(undocumentedRoutes); i += 2 {
		omitted[undocumentedRoutes[i]+" "+undocumentedRoutes[i+1]] = true
	}
	parameter := regexp.MustCompile(`\{([a-z]+)ID\}`)
	routed := map[string]bool{}
	for _, spec := range routes {
		if omitted[spec.method+" "+spec.pattern] {
			continue
		}
		path := parameter.ReplaceAllString(spec.pattern, "{${1}_id}")
		routed[strings.ToLower(spec.method)+" "+path] = true
		if document.Paths[path][strings.ToLower(spec.method)] == nil {
			t.Errorf("openapi.json missing %s %s", spec.method, path)
		}
	}
	for path, operations := range document.Paths {
		for method := range operations {
			if !routed[method+" "+path] {
				t.Errorf("openapi.json lists unrouted %s %s", method, path)
			}
		}
	}
}

var updateOpenAPI = flag.Bool("update", false, "rewrite openapi.json in its canonical format")

// One value per line and sorted keys keep unrelated API changes from conflicting in Git.
func TestOpenAPIFormat(t *testing.T) {
	const path = "contract-docs/openapi.json"
	content, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(content))
	decoder.UseNumber()
	var document any
	if err := decoder.Decode(&document); err != nil {
		t.Fatal(err)
	}
	var formatted bytes.Buffer
	encoder := json.NewEncoder(&formatted)
	encoder.SetEscapeHTML(false)
	encoder.SetIndent("", "  ")
	if err := encoder.Encode(document); err != nil {
		t.Fatal(err)
	}
	if bytes.Equal(content, formatted.Bytes()) {
		return
	}
	if !*updateOpenAPI {
		t.Fatal("openapi.json is not indented with sorted keys; from server, run: go test ./internal/httpapi -run TestOpenAPIFormat -update")
	}
	if err := os.WriteFile(path, formatted.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}
}

func samplePath(pattern string) string {
	for _, name := range []string{"itemID", "executionID", "captainID", "runnerID", "writerID", "passID", "repositoryID"} {
		pattern = strings.ReplaceAll(pattern, "{"+name+"}", strings.Repeat("a", 32))
	}
	return strings.NewReplacer("{number}", "1", "{label}", "group", "{revision}", strings.Repeat("b", 64), "{asset...}", "app.js").Replace(pattern)
}

func TestRouteOriginMatrix(t *testing.T) {
	tests := []struct {
		method, path, role, origin, site, want string
	}{
		{"POST", "/v1/items", "owner", "http://evil", "", "Browser writes require a same-origin request"},
		{"POST", "/v1/items", "runner", "http://evil", "", "Owner token required"},
		{"POST", "/v1/repositories", "owner", "http://evil", "", ""},
		{"PUT", "/v1/dispatch/settings", "owner", "", "", ""},
		{"PUT", "/v1/dispatch/settings", "owner", "", "same-origin", "Browser writes require a same-origin request"},
		{"POST", "/operator/api/items", "local", "", "", "Local dashboard actions require a same-origin request"},
		{"POST", "/operator/api/items", "owner", "", "", ""},
		{"POST", "/operator/api/items", "local", "http://localhost", "", ""},
		{"POST", "/operator/api/items", "owner", "http://evil", "", "Browser writes require a same-origin request"},
		{"POST", "/operator/api/items", "runner", "http://evil", "", "Owner token required"},
		{"GET", "/operator/api/repositories", "local", "http://evil", "", "Local dashboard actions require a same-origin request"},
		{"GET", "/operator/api/repositories", "owner", "http://evil", "", ""},
		{"GET", "/v1/operator/overview", "local", "http://evil", "", ""},
	}
	for _, tt := range tests {
		t.Run(tt.method+" "+tt.path+"/"+tt.role+"/"+tt.origin+"/"+tt.site, func(t *testing.T) {
			target, _ := match(tt.path, tt.method)
			request := httptest.NewRequest(tt.method, "http://localhost"+tt.path, nil)
			if tt.origin != "" {
				request.Header.Set("Origin", tt.origin)
			}
			if tt.site != "" {
				request.Header.Set("Sec-Fetch-Site", tt.site)
			}
			q := requestState{route: target, role: tt.role}
			if got := q.refusal(request); got != tt.want {
				t.Fatalf("refusal %q, want %q", got, tt.want)
			}
		})
	}
}

func TestRouteMethodAllowUsesRegisteredMethods(t *testing.T) {
	methodsByPattern := map[string][]string{}
	for _, spec := range routes {
		methodsByPattern[spec.pattern] = append(methodsByPattern[spec.pattern], spec.method)
	}
	for pattern, methods := range methodsByPattern {
		t.Run(pattern, func(t *testing.T) {
			path := samplePath(pattern)
			for _, method := range []string{"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"} {
				if strings.Contains(" "+strings.Join(methods, " ")+" ", " "+method+" ") {
					continue
				}
				response := httptest.NewRecorder()
				(&Handler{}).ServeHTTP(response, httptest.NewRequest(method, path, nil))
				want := strings.Join(methods, ", ")
				if response.Code != http.StatusMethodNotAllowed || response.Header().Get("Allow") != want {
					t.Errorf("%s: status %d, Allow %q; want 405, %q", method, response.Code, response.Header().Get("Allow"), want)
				}
			}
		})
	}
}
