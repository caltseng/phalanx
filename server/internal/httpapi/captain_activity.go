package httpapi

import (
	"log/slog"
	"net/http"
	"strings"
)

func (h *Handler) captainActivityResponse(w http.ResponseWriter, r *http.Request, q *requestState) http.ResponseWriter {
	if q.session || (q.role != "owner" && q.role != "runner") || !strings.HasPrefix(q.route.pattern, "/v1/") {
		return w
	}
	id := r.Header.Get("X-Phalanx-Captain-ID")
	session := r.Header.Get("X-Phalanx-Captain-Session")
	switch q.route.name {
	case "captainHeartbeat", "captainRegister", "captainRemove", "captainTransfer":
		return w
	}
	if id == "" && session == "" && !q.bodyPresent {
		return w
	}
	return captainActivityWriter{ResponseWriter: w, refresh: func() {
		if q.captainActor != "" {
			id, session = q.captainActor, ""
		}
		if id == "" && session == "" {
			return
		}
		if err := h.App.CaptainActivity(q.ctx, id, session); err != nil {
			// A business mutation may already have committed. Report the liveness
			// failure separately rather than returning an error that could replay it.
			w.Header().Set("X-Phalanx-Liveness", "unconfirmed")
			logger := h.Logger
			if logger == nil {
				logger = slog.Default()
			}
			logger.Error("Could not refresh Captain liveness", "error", err)
		}
	}}
}

type captainActivityWriter struct {
	http.ResponseWriter
	refresh func()
}

func (w captainActivityWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w captainActivityWriter) WriteHeader(status int) {
	if status >= 200 && status < 300 || status == http.StatusNotModified {
		w.refresh()
	}
	w.ResponseWriter.WriteHeader(status)
}
