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
	Operations      context.Context // nil preserves the local unbounded drain
	Admission       context.Context
	dispatch        func() // test-only barrier at mutation dispatch, never wire/config input
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !h.admit(w) {
		return
	}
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
	// Dispatched Python work survives caller disconnect, including admission.
	q := &requestState{ctx: context.WithoutCancel(r.Context()), route: route}
	if h.Operations != nil {
		ctx, cancel := context.WithCancel(q.ctx)
		stop := context.AfterFunc(h.Operations, cancel)
		defer func() { stop(); cancel() }()
		q.ctx = ctx
	}
	if route.policy != public {
		if !h.readBody(w, r, q) || !h.authorize(w, r, q) {
			return
		}
		q.validatePath()
		if !route.body && len(q.pathIssues) > 0 && route.operation != opOperatorGroup && route.operation != opOperatorTimeline {
			writeValidationError(w, q.pathIssues)
			return
		}
		if !q.prepareOperation(w, r) {
			return
		}
	}
	if h.admit(w) {
		route.serve(h, w, r, q)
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
	if q.route.body {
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
	if q.route.body {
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
	var pathIssues []contract.Issue
	if route.itemID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.itemID, "item_id")...)
	}
	if route.executionID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.executionID, "execution_id")...)
	}
	if route.captainID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.captainID, "captain_id")...)
	}
	if route.runnerID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.runnerID, "runner_id")...)
	}
	if route.writerID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.writerID, "writer_id")...)
	}
	if route.passID != "" {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.passID, "pass_id")...)
	}
	if route.repositoryID != "" && route.policy != boardOwner {
		pathIssues = append(pathIssues, contract.ValidateIdentifier(route.repositoryID, "repository_id")...)
	}
	if route.label != "" {
		pathIssues = append(pathIssues, contract.ValidateLabel(route.label, "path")...)
	}
	var pathNumber json.Number
	if route.number != "" {
		var issues []contract.Issue
		pathNumber, issues = contract.ValidatePathInteger(route.number, "number")
		pathIssues = append(pathIssues, issues...)
	}
	if route.revision != "" {
		pathIssues = append(pathIssues, contract.ValidateRevision(route.revision)...)
	}
	q.pathIssues, q.pathNumber = pathIssues, pathNumber

}

func requestKey(r *http.Request) (*string, []contract.Issue) {
	if values, exists := r.Header["Idempotency-Key"]; exists && len(values) > 0 {
		value := values[0]
		return &value, contract.ValidateKey(value)
	}
	return nil, nil
}

func (q *requestState) prepareOperation(w http.ResponseWriter, r *http.Request) bool {
	switch q.route.operation {
	case opCaptainRegister, opCaptainAction, opWriterResult, opWriterStop,
		opReply, opSteer, opRerun, opSetTitle, opRetryFinalization, opCancel, opCloseFailure, opIntake:
		var issues []contract.Issue
		q.key, issues = requestKey(r)
		q.pathIssues = append(q.pathIssues, issues...)
		if q.key == nil && (q.route.operation == opReply || q.route.operation == opSetTitle) {
			q.pathIssues = append(q.pathIssues, contract.Issue{Loc: []any{"header", "Idempotency-Key"}, Msg: "Field required"})
		}
	}
	if q.route.body && !q.bodyPresent && q.route.operation != opReconcilerHeartbeat {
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

func sameOrigin(r *http.Request) bool {
	origin, present := r.Header["Origin"]
	site, sitePresent := r.Header["Sec-Fetch-Site"]
	value := ""
	if len(origin) > 0 {
		value = origin[0]
	}
	return (!present || value == scheme(r)+"://"+r.Host) &&
		(!sitePresent || (len(site) > 0 && site[0] == "same-origin" && present))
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
