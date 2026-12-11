package httpapi

import (
	"errors"
	"net/http"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func (h *Handler) serveHealth(w http.ResponseWriter, r *http.Request, q *requestState) {
	if err := h.App.Store.Health(q.ctx); err != nil {
		detail := "SQLite store unavailable"
		var failure *storage.Failure
		if errors.As(err, &failure) {
			detail = failure.Backend + " store unavailable"
		}
		if storage.IsBusy(err) && failure != nil && failure.Backend != "SQLite" {
			w.Header().Set("Retry-After", "1")
		}
		writeJSON(w, 503, map[string]any{"detail": detail})
	} else {
		writeJSON(w, 200, map[string]any{"status": "ok"})
	}
}

func (h *Handler) serveOperatorShell(w http.ResponseWriter, r *http.Request, q *requestState) {
	var issues []contract.Issue
	if q.route.itemID != "" {
		issues = contract.ValidateBoardIdentifier(q.route.itemID, "item_id")
	} else if q.route.executionID != "" {
		issues = contract.ValidateBoardIdentifier(q.route.executionID, "execution_id")
	}
	if len(issues) > 0 {
		writeValidationError(w, issues)
		return
	}
	h.serveAsset(w, r, true)
}

func (h *Handler) serveOperatorAsset(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveAsset(w, r, false)
}

// serveLanding serves the public product page at the site root; it reads no credentials or state.
func (h *Handler) serveLanding(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveNamedAsset(w, r, "landing.html", true, landingCSP)
}

func (h *Handler) serveFavicon(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveNamedAsset(w, r, "landing/favicon.svg", false, scribeCSP)
}

func (h *Handler) serveDocumentationRoute(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveDocumentation(w, r)
}
