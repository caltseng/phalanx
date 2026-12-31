// Package httpapi owns routing, wire validation, role/scope checks, and errors.
package httpapi

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strings"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type Handler struct {
	App             *application.App
	Owner           string
	Runner          string
	Logger          *slog.Logger
	Home            *string
	LocalBoard      bool
	AssetsDirectory string
	BoardRevision   string
	Google          *GoogleSignIn   // nil disables browser Google sign-in
	GoogleIntake    *GoogleIntake   // nil disables Google access-token intake
	Operations      context.Context // nil preserves the local unbounded drain
	Admission       context.Context
	Maintenance     *MaintenanceReceiver // nil disables the protected maintenance receiver
	dispatch        func()               // test-only barrier at mutation dispatch, never wire/config input
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	// Only the top-level pipeline reaches the receiver: MCP re-enters serveHTTP.
	if h.Maintenance != nil && r.URL.Path == MaintenancePath {
		h.serveMaintenance(w, r)
		return
	}
	if !h.admit(w) {
		return
	}
	if h.Maintenance != nil && h.Maintenance.External {
		r, w = h.maintenanceProducer(r, w)
	}
	h.serveHTTP(w, r, match, false)
}

// Pass the matcher through to MCP so tool calls can re-enter this pipeline without a
// dependency from the route table's handlers back to the table initializer.
func (h *Handler) serveHTTP(w http.ResponseWriter, r *http.Request, match routeMatcher, recheckIntake bool) {
	route, allowed := match(r.URL.Path, r.Method)
	if route.routeSpec == nil {
		writeJSON(w, http.StatusNotFound, map[string]any{"detail": "Not Found"})
		return
	}
	if r.Method != route.method {
		w.Header().Set("Allow", allowed)
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"detail": "Method Not Allowed"})
		return
	}
	// Dispatched work survives caller disconnect, including admission.
	q := &requestState{ctx: context.WithoutCancel(r.Context()), route: route, match: match}
	if h.Operations != nil {
		ctx, cancel := context.WithCancel(q.ctx)
		stop := context.AfterFunc(h.Operations, cancel)
		defer func() { stop(); cancel() }()
		q.ctx = ctx
	}
	if route.policy != public {
		if !h.readBody(w, r, q) || !h.authorize(w, r, q, recheckIntake) {
			return
		}
		q.validatePath()
		if !route.readsBody() && !route.has(pathWithQuery) && len(q.pathIssues) > 0 {
			writeValidationError(w, q.pathIssues)
			return
		}
		if !q.prepareOperation(w, r) {
			return
		}
	}
	if h.admit(w) {
		if h.BoardRevision != "" && r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/v1/operator/") {
			w.Header().Set("X-Scribe-Revision", h.BoardRevision)
		}
		route.serve(h, h.captainActivityResponse(w, r, q), r, q)
	}
}

func (h *Handler) admit(w http.ResponseWriter) bool {
	if h.Admission != nil && h.Admission.Err() != nil {
		w.Header().Set("Retry-After", "1")
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"detail": "Server shutting down"})
		return false
	}
	return true
}

func (h *Handler) readBody(w http.ResponseWriter, r *http.Request, q *requestState) bool {
	var data []byte
	var err error
	if q.route.readsBody() {
		data, err = io.ReadAll(r.Body)
	} else {
		// Even ignored bodies must leave no unread request bytes that can
		// reset an authorization reply when the connection closes.
		_, err = io.Copy(io.Discard, r.Body)
	}
	if err != nil {
		if h.Logger != nil {
			h.Logger.Error("HTTP body framing failed", "error", err)
		}
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.WriteHeader(400)
		w.Write([]byte("Invalid HTTP request received."))
		return false
	}
	if q.route.readsBody() {
		if len(data) > 0 {
			q.bodyPresent = true
			q.input, q.keys, err = contract.Decode(data)
			if err != nil {
				writeValidationError(w, []contract.Issue{
					{Loc: []any{"body"}, Msg: "Invalid JSON body"},
				})
				return false
			}
			if containsNUL(q.input) {
				writeValidationError(w, []contract.Issue{
					{Loc: []any{"body"}, Msg: "JSON strings must not contain U+0000"},
				})
				return false
			}
		}
	}
	return true
}

func containsNUL(value any) bool {
	switch value := value.(type) {
	case string:
		return strings.ContainsRune(value, 0)
	case []any:
		for _, entry := range value {
			if containsNUL(entry) {
				return true
			}
		}
	case map[string]any:
		for key, entry := range value {
			if strings.ContainsRune(key, 0) || containsNUL(entry) {
				return true
			}
		}
	}
	return false
}

func (q *requestState) validatePath() {
	route := q.route
	repositoryID := route.repositoryID
	if route.policy == boardOwner {
		repositoryID = ""
	}
	identifiers := [...]struct{ value, field string }{
		{route.itemID, "item_id"}, {route.executionID, "execution_id"}, {route.captainID, "captain_id"},
		{route.runnerID, "runner_id"}, {route.writerID, "writer_id"}, {route.passID, "pass_id"},
		{repositoryID, "repository_id"},
	}
	for _, identifier := range identifiers {
		if identifier.value != "" {
			q.pathIssues = append(q.pathIssues, contract.ValidateIdentifier(identifier.value, identifier.field)...)
		}
	}
	if route.label != "" {
		q.pathIssues = append(q.pathIssues, contract.ValidateLabel(route.label, "path")...)
	}
	if route.number != "" {
		var issues []contract.Issue
		q.pathNumber, issues = contract.ValidatePathInteger(route.number, "number")
		q.pathIssues = append(q.pathIssues, issues...)
	}
	if route.revision != "" {
		q.pathIssues = append(q.pathIssues, contract.ValidateRevision(route.revision)...)
	}
}

func requestKey(r *http.Request) (*string, []contract.Issue) {
	if values, exists := r.Header["Idempotency-Key"]; exists && len(values) > 0 {
		value := values[0]
		return &value, contract.ValidateKey(value)
	}
	return nil, nil
}

func (q *requestState) prepareOperation(w http.ResponseWriter, r *http.Request) bool {
	if q.route.has(keyOptional | keyRequired) {
		var issues []contract.Issue
		q.key, issues = requestKey(r)
		q.pathIssues = append(q.pathIssues, issues...)
		if q.key == nil && q.route.has(keyRequired) && q.role == "intake" && q.bodyPresent {
			// Google-token callers, such as MCP tool calls without idempotency_key, may omit
			// the header, so their key is derived from identity, route and body: identical retries replay.
			body, _ := json.Marshal(q.input)
			key := "google-intake-" + contract.Digest(q.actor+"\n"+r.Method+" "+r.URL.Path+"\n"+string(body))
			q.key = &key
		}
		if q.key == nil && q.route.has(keyRequired) {
			q.pathIssues = append(q.pathIssues, contract.Issue{Loc: []any{"header", "Idempotency-Key"}, Msg: "Field required"})
		}
	}
	if q.route.has(jsonBody) && !q.bodyPresent {
		writeValidationError(w, append(q.pathIssues, missingBody()...))
		return false
	}
	return true
}

func (h *Handler) authenticate(ctx context.Context, r *http.Request, itemID, executionID string) (string, string, error) {
	authorization := r.Header.Get("Authorization")
	scheme, token, found := strings.Cut(authorization, " ")
	if !found || !strings.EqualFold(scheme, "bearer") || token == "" {
		return "", "", nil
	}
	if subtle.ConstantTimeCompare([]byte(token), []byte(h.Owner)) == 1 {
		return "owner", "", nil
	}
	if subtle.ConstantTimeCompare([]byte(token), []byte(h.Runner)) == 1 {
		return "runner", "", nil
	}
	var writer storage.Writer
	err := h.App.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		writer, err = tx.Writer(contract.Digest(token))
		return err
	})
	if err == storage.ErrNotFound {
		return "", "", nil
	}
	if err != nil {
		return "", "", err
	}
	if r.URL.Path == "/v1/writer" || strings.HasPrefix(r.URL.Path, "/v1/writer/") {
		return "writer", writer.ID, nil
	}
	if itemID != writer.ItemID || (executionID != "" && executionID != writer.ExecutionID) {
		return "out_of_scope", "", nil
	}
	return "writer", writer.ID, nil
}

func scheme(r *http.Request) string {
	if value, ok := r.Context().Value(proxySchemeKey{}).(string); ok {
		return value
	}
	if r.TLS != nil {
		return "https"
	}
	return "http"
}

// sameOrigin also accepts the operator-configured public origin, so a TLS-terminating
// proxy (e.g. Cloud Run) works without trusting forwarded scheme headers.
func sameOrigin(r *http.Request, public string) bool {
	origin, present := r.Header["Origin"]
	site, sitePresent := r.Header["Sec-Fetch-Site"]
	value := ""
	if len(origin) > 0 {
		value = origin[0]
	}
	return (!present || originMatches(r, value, public)) &&
		(!sitePresent || (len(site) > 0 && site[0] == "same-origin" && present))
}

func originMatches(r *http.Request, origin, public string) bool {
	return origin == scheme(r)+"://"+r.Host || (public != "" && origin == public)
}

func missingBody() []contract.Issue {
	return []contract.Issue{{Loc: []any{"body"}, Msg: "Field required"}}
}

func writeValidationError(w http.ResponseWriter, issues []contract.Issue) {
	writeJSON(w, http.StatusUnprocessableEntity, map[string]any{"detail": issues})
}

func (h *Handler) failure(w http.ResponseWriter, err error) {
	var missing *application.Missing
	var conflict *application.Conflict
	var forbidden *application.Forbidden
	var bad *application.BadRequest
	switch {
	case errors.As(err, &missing):
		writeJSON(w, 404, map[string]any{"detail": missing.Message})
	case errors.As(err, &conflict):
		writeJSON(w, 409, map[string]any{"detail": conflict.Message})
	case errors.As(err, &forbidden):
		writeJSON(w, 403, map[string]any{"detail": forbidden.Message})
	case errors.As(err, &bad):
		writeJSON(w, 400, map[string]any{"detail": bad.Message})
	case storage.IsBusy(err):
		w.Header().Set("Retry-After", "1")
		writeJSON(w, 503, map[string]any{"detail": storage.UnavailableMessage(err)})
	default:
		if h.Logger != nil {
			// No payload, authorization, token, or database rows in diagnostics.
			h.Logger.Error("HTTP operation failed", "error", err)
		}
		internalError(w)
	}
}

func (h *Handler) respond(w http.ResponseWriter, status int, value any, err error) {
	if err != nil {
		h.failure(w, err)
		return
	}
	writeJSONValue(w, status, value, true)
}

func writeJSON(w http.ResponseWriter, status int, value any) {
	writeJSONValue(w, status, value, false)
}

func writeJSONValue(w http.ResponseWriter, status int, value any, escapeHTML bool) {
	if data, ok := value.(application.EncodedResponse); ok {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		w.Write(data.JSON)
		return
	}
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	// Preserve application responses' historical HTML escaping.
	encoder.SetEscapeHTML(escapeHTML)
	if err := encoder.Encode(value); err != nil {
		slog.Error("Could not encode HTTP response", "error", err)
		internalError(w)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	w.Write(bytes.TrimSuffix(buffer.Bytes(), []byte("\n")))
}

func internalError(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.WriteHeader(500)
	w.Write([]byte("Internal Server Error"))
}
