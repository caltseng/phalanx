package httpapi

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
)

// The remote MCP endpoint (streamable HTTP transport, JSON responses only) lets a ChatGPT
// custom MCP plugin file and answer work with a Google access token. Each tool call is
// served by the matching intake REST route with the caller's own Authorization header, so
// authentication, the intake scope, validation, idempotency and limits stay identical.

const (
	mcpPath           = "/mcp"
	mcpMetadataPath   = "/.well-known/oauth-protected-resource"
	mcpLatestProtocol = "2025-06-18"
)

var mcpProtocols = []string{"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}

// mcpScopes are the Google scopes the intake check needs: tokeninfo reports the email only
// for tokens granted the email scope.
var mcpScopes = []string{"openid", "email"}

type mcpTool struct {
	name, method, path, route, description string
	readOnly                               bool
}

// mcpTools names stable tools: saved plugin configurations call them by name.
var mcpTools = []mcpTool{
	{"listRepositories", "GET", "/v1/repositories", "repositories",
		"List repositories registered with Phalanx. Use a repository's id as repository_id when creating an item.", true},
	{"createItem", "POST", "/v1/items", "intake",
		"File a new Phalanx work item for a registered repository. goal states the work; target defaults to checked_in (merged). " +
			"Pass a new idempotency_key for each new item and reuse it when retrying, so a retry cannot file a duplicate. " +
			"Returns the item, including its id and current execution.", false},
	{"getItem", "GET", "/v1/items/{item_id}", "inspect",
		"Read a work item and its current execution, including its id, status, stage and version.", true},
	{"getOwnerInbox", "GET", "/v1/owner/inbox", "inbox",
		"List executions waiting for an owner answer, with each question, its item and execution ids and the version to pass as expected_version.", true},
	{"replyToItem", "POST", "/v1/items/{item_id}/executions/{execution_id}/reply", "reply",
		"Answer the question a waiting execution asked. expected_version must be the execution's current version from getOwnerInbox or getItem.", false},
}

var mcpSchemas = sync.OnceValues(buildMCPSchemas)

// buildMCPSchemas derives each tool's input schema from openapi.json: path and query
// parameters, the Idempotency-Key header as idempotency_key, and the JSON body properties.
// References are inlined because MCP clients do not resolve them.
func buildMCPSchemas() (map[string]map[string]any, error) {
	content, err := contractDocumentation.ReadFile("contract-docs/openapi.json")
	if err != nil {
		return nil, err
	}
	var document struct {
		Paths      map[string]map[string]map[string]any `json:"paths"`
		Components struct {
			Schemas map[string]any `json:"schemas"`
		} `json:"components"`
	}
	decoder := json.NewDecoder(bytes.NewReader(content))
	decoder.UseNumber()
	if err := decoder.Decode(&document); err != nil {
		return nil, err
	}
	var inline func(any, int) any
	inline = func(value any, depth int) any {
		if depth > 16 {
			return map[string]any{}
		}
		switch value := value.(type) {
		case map[string]any:
			result := map[string]any{}
			if ref, ok := value["$ref"].(string); ok {
				if target, ok := inline(document.Components.Schemas[strings.TrimPrefix(ref, "#/components/schemas/")], depth+1).(map[string]any); ok {
					result = target
				}
			}
			for key, entry := range value {
				if _, label := entry.(string); key == "$ref" || (key == "title" && label) {
					continue
				}
				result[key] = inline(entry, depth+1)
			}
			return result
		case []any:
			result := make([]any, len(value))
			for i, entry := range value {
				result[i] = inline(entry, depth+1)
			}
			return result
		}
		return value
	}
	schemas := map[string]map[string]any{}
	for _, tool := range mcpTools {
		operation := document.Paths[tool.path][strings.ToLower(tool.method)]
		if operation == nil {
			return nil, fmt.Errorf("openapi.json lacks %s %s", tool.method, tool.path)
		}
		properties, required := map[string]any{}, []any{}
		for _, parameter := range asList(operation["parameters"]) {
			entry, _ := parameter.(map[string]any)
			name, _ := entry["name"].(string)
			switch entry["in"] {
			case "header":
				if name != "Idempotency-Key" {
					continue
				}
				name = "idempotency_key"
			case "path":
				required = append(required, name)
			}
			properties[name] = inline(entry["schema"], 0)
		}
		if body, ok := operation["requestBody"].(map[string]any); ok {
			content, _ := body["content"].(map[string]any)
			media, _ := content["application/json"].(map[string]any)
			schema, _ := inline(media["schema"], 0).(map[string]any)
			fields, _ := schema["properties"].(map[string]any)
			for name, field := range fields {
				properties[name] = field
			}
			required = append(required, asList(schema["required"])...)
		}
		schema := map[string]any{"type": "object", "properties": properties, "additionalProperties": false}
		if len(required) > 0 {
			schema["required"] = required
		}
		schemas[tool.name] = schema
	}
	return schemas, nil
}

func asList(value any) []any {
	list, _ := value.([]any)
	return list
}

// mcpOrigin is the configured public origin, or this request's origin.
func (h *Handler) mcpOrigin(r *http.Request) string {
	if origin := h.Google.publicOrigin(); origin != "" {
		return origin
	}
	return scheme(r) + "://" + r.Host
}

// mcpChallenge points an unauthenticated MCP client at the protected-resource metadata.
func (h *Handler) mcpChallenge(r *http.Request) string {
	return fmt.Sprintf(`Bearer resource_metadata="%s%s%s", scope="%s"`,
		h.mcpOrigin(r), mcpMetadataPath, mcpPath, strings.Join(mcpScopes, " "))
}

// serveMCPMetadata publishes OAuth 2.0 protected-resource metadata (RFC 9728) naming
// Google as the authorization server, at both the path-suffixed and root locations.
func (h *Handler) serveMCPMetadata(w http.ResponseWriter, r *http.Request, q *requestState) {
	if h.GoogleIntake == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"detail": "Not Found"})
		return
	}
	writeJSON(w, 200, map[string]any{
		"resource":                 h.mcpOrigin(r) + mcpPath,
		"authorization_servers":    []string{"https://accounts.google.com"},
		"scopes_supported":         mcpScopes,
		"bearer_methods_supported": []string{"header"},
		"resource_name":            "Phalanx intake",
	})
}

// serveMCPStream refuses the optional server-to-client SSE stream; this server only
// answers POSTed messages.
func (h *Handler) serveMCPStream(w http.ResponseWriter, r *http.Request, q *requestState) {
	w.Header().Set("Allow", "POST")
	writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"detail": "Method Not Allowed"})
}

type mcpError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

// serveMCP dispatches tool calls back through the routes table, so it is bound here rather
// than in the table's initializer, which would be an initialization cycle.
func init() {
	for i := range routes {
		if routes[i].name == "mcp" {
			routes[i].serve = (*Handler).serveMCP
		}
	}
}

func (h *Handler) serveMCP(w http.ResponseWriter, r *http.Request, q *requestState) {
	message, ok := q.input.(map[string]any)
	if !ok {
		writeJSON(w, 400, map[string]any{"jsonrpc": "2.0", "id": nil,
			"error": mcpError{-32600, "Expected one JSON-RPC message; batches are not supported"}})
		return
	}
	id, hasID := message["id"]
	method, _ := message["method"].(string)
	_, answer := message["result"]
	_, refusal := message["error"]
	if !hasID || (method == "" && (answer || refusal)) {
		// Notifications and client responses need no answer.
		w.WriteHeader(http.StatusAccepted)
		return
	}
	if message["jsonrpc"] != "2.0" || method == "" {
		writeJSON(w, 400, map[string]any{"jsonrpc": "2.0", "id": id, "error": mcpError{-32600, "Invalid JSON-RPC request"}})
		return
	}
	params, _ := message["params"].(map[string]any)
	var result any
	var failure *mcpError
	switch method {
	case "initialize":
		requested, _ := params["protocolVersion"].(string)
		version := mcpLatestProtocol
		if slices.Contains(mcpProtocols, requested) {
			version = requested
		}
		result = map[string]any{
			"protocolVersion": version,
			"capabilities":    map[string]any{"tools": map[string]any{"listChanged": false}},
			"serverInfo":      map[string]any{"name": "phalanx-intake", "title": "Phalanx", "version": "1"},
			"instructions": "File, read and answer Phalanx work items. Call listRepositories before createItem, " +
				"and getOwnerInbox for the expected_version before replyToItem.",
		}
	case "ping":
		result = map[string]any{}
	case "tools/list":
		schemas, err := mcpSchemas()
		if err != nil {
			h.failure(w, err)
			return
		}
		tools := make([]any, 0, len(mcpTools))
		for _, tool := range mcpTools {
			tools = append(tools, map[string]any{
				"name": tool.name, "description": tool.description, "inputSchema": schemas[tool.name],
				"annotations": map[string]any{"readOnlyHint": tool.readOnly, "destructiveHint": false,
					"idempotentHint": tool.readOnly, "openWorldHint": false},
			})
		}
		result = map[string]any{"tools": tools}
	case "tools/call":
		result, failure = h.callMCPTool(r, params)
	default:
		failure = &mcpError{-32601, "Method not found"}
	}
	response := map[string]any{"jsonrpc": "2.0", "id": id}
	if failure != nil {
		response["error"] = failure
	} else {
		response["result"] = result
	}
	writeJSON(w, 200, response)
}

// callMCPTool serves a tool call through its intake REST route.
func (h *Handler) callMCPTool(r *http.Request, params map[string]any) (any, *mcpError) {
	name, _ := params["name"].(string)
	index := slices.IndexFunc(mcpTools, func(tool mcpTool) bool { return tool.name == name })
	if index < 0 {
		return nil, &mcpError{-32602, "Unknown tool"}
	}
	tool := mcpTools[index]
	arguments := map[string]any{}
	switch value := params["arguments"].(type) {
	case nil:
	case map[string]any:
		for key, entry := range value {
			arguments[key] = entry
		}
	default:
		return nil, &mcpError{-32602, "arguments must be an object"}
	}
	schemas, err := mcpSchemas()
	if err != nil {
		return nil, &mcpError{-32603, "Internal error"}
	}
	properties, _ := schemas[tool.name]["properties"].(map[string]any)
	for key := range arguments {
		if properties[key] == nil {
			return mcpText(fmt.Sprintf("Unknown argument %q", key), true), nil
		}
	}
	path := tool.path
	for _, parameter := range []string{"item_id", "execution_id"} {
		if !strings.Contains(path, "{"+parameter+"}") {
			continue
		}
		value, _ := arguments[parameter].(string)
		if value == "" {
			return mcpText(parameter+" is required", true), nil
		}
		path = strings.Replace(path, "{"+parameter+"}", value, 1)
		delete(arguments, parameter)
	}
	// Identifiers cannot redirect the call: the path must still match this tool's route.
	if target, _ := match(path, tool.method); target.routeSpec == nil || target.name != tool.route ||
		target.method != tool.method || !target.has(intakeScope) {
		return mcpText("Invalid item_id or execution_id", true), nil
	}
	header := http.Header{}
	if authorization := r.Header.Values("Authorization"); len(authorization) > 0 {
		header["Authorization"] = authorization
	}
	if value, present := arguments["idempotency_key"]; present {
		key, ok := value.(string)
		if !ok {
			return mcpText("idempotency_key must be a string", true), nil
		}
		header.Set("Idempotency-Key", key)
		delete(arguments, "idempotency_key")
	}
	query := url.Values{}
	var body []byte
	if tool.method == "GET" {
		for key, value := range arguments {
			switch value := value.(type) {
			case string:
				query.Set(key, value)
			case json.Number:
				query.Set(key, value.String())
			case nil:
			default:
				return mcpText(key+" must be a string or number", true), nil
			}
		}
	} else {
		body, _ = json.Marshal(arguments)
		header.Set("Content-Type", "application/json")
	}
	request, err := http.NewRequestWithContext(r.Context(), tool.method, "/", bytes.NewReader(body))
	if err != nil {
		return nil, &mcpError{-32603, "Internal error"}
	}
	request.URL = &url.URL{Path: path, RawQuery: query.Encode()}
	request.RequestURI = request.URL.RequestURI()
	request.Host, request.RemoteAddr, request.TLS, request.Header = r.Host, r.RemoteAddr, r.TLS, header
	response := &mcpRecorder{header: http.Header{}}
	h.ServeHTTP(response, request)
	text := response.body.String()
	if response.status >= 400 {
		return mcpText(fmt.Sprintf("HTTP %d: %s", response.status, text), true), nil
	}
	result := mcpText(text, false)
	var structured any
	if json.Unmarshal(response.body.Bytes(), &structured) == nil {
		if object, ok := structured.(map[string]any); ok {
			result["structuredContent"] = object
		}
	}
	return result, nil
}

func mcpText(text string, isError bool) map[string]any {
	return map[string]any{"content": []any{map[string]any{"type": "text", "text": text}}, "isError": isError}
}

// mcpRecorder captures a tool call's REST response.
type mcpRecorder struct {
	header http.Header
	status int
	body   bytes.Buffer
}

func (m *mcpRecorder) Header() http.Header { return m.header }

func (m *mcpRecorder) WriteHeader(status int) {
	if m.status == 0 {
		m.status = status
	}
}

func (m *mcpRecorder) Write(data []byte) (int, error) {
	if m.status == 0 {
		m.status = 200
	}
	return m.body.Write(data)
}
