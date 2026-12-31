package httpapi

import (
	"context"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
)

// MaintenancePath is the protected request-driven maintenance receiver. It is
// outside the route table, so MCP and ordinary credential dispatch cannot reach it.
const MaintenancePath = "/internal/maintenance"

const (
	maintenanceHandlerBudget = 30 * time.Second
	maintenanceReserve       = 5 * time.Second
	maintenanceUnitTimeout   = 6 * time.Second
)

var wakeGeneration = regexp.MustCompile(`^[0-9a-f]{32}$`)

// MaintenanceReceiver accepts only Google-signed ID tokens for the exact service
// origin from the pinned Cloud Tasks or Cloud Scheduler identity. A wake carries
// no item data or commands: it only means inspect the database.
type MaintenanceReceiver struct {
	Audience   string // canonical https service origin
	Queue      string // projects/<project>/locations/<location>/queues/<queue>
	Task       GoogleIdentity
	Scheduler  GoogleIdentity
	Keys       *GoogleKeys
	Dispatcher application.WakeDispatcher
	Budget     time.Duration // zero uses the 30-second handler budget
}

func (m *MaintenanceReceiver) budget() time.Duration {
	if m.Budget > 0 {
		return m.Budget
	}
	return maintenanceHandlerBudget
}

func maintenanceDenied(w http.ResponseWriter, status int) {
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
}

// serveMaintenance returns 204 only after successful processing and handoff,
// or for a stale or overlapping delivery; retryable failures are non-2xx.
func (h *Handler) serveMaintenance(w http.ResponseWriter, r *http.Request) {
	m := h.Maintenance
	started := time.Now()
	// Leave no unread request bytes that could reset the reply.
	read, _ := io.Copy(io.Discard, io.LimitReader(r.Body, 64<<10))
	if !h.admit(w) {
		return
	}
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		maintenanceDenied(w, http.StatusMethodNotAllowed)
		return
	}
	ctx, cancel := context.WithDeadline(context.WithoutCancel(r.Context()), started.Add(m.budget()))
	defer cancel()
	if h.Operations != nil {
		defer context.AfterFunc(h.Operations, cancel)()
	}
	generation, ok := m.authenticate(ctx, r)
	if !ok {
		w.Header().Set("WWW-Authenticate", "Bearer")
		maintenanceDenied(w, http.StatusUnauthorized)
		return
	}
	if read != 0 || r.ContentLength > 0 || len(r.TransferEncoding) != 0 || r.URL.RawQuery != "" {
		maintenanceDenied(w, http.StatusBadRequest)
		return
	}
	if !h.admit(w) {
		return
	}
	err := h.App.ServeMaintenanceWake(ctx, application.MaintenanceWake{Generation: generation,
		Admission: h.Admission, Reserve: maintenanceReserve, UnitTimeout: maintenanceUnitTimeout}, m.Dispatcher)
	if err != nil {
		if h.Logger != nil && !errors.Is(err, application.ErrWakeTaskRetry) {
			// No token, header or row data in diagnostics.
			h.Logger.Error("Maintenance wake failed", "sweep", generation == "", "error", err)
		}
		w.Header().Set("Retry-After", "1")
		maintenanceDenied(w, http.StatusServiceUnavailable)
		return
	}
	maintenanceDenied(w, http.StatusNoContent)
}

// authenticate returns the delivered task generation, or empty for the sweep.
func (m *MaintenanceReceiver) authenticate(ctx context.Context, r *http.Request) (string, bool) {
	values := r.Header.Values("Authorization")
	if len(values) != 1 || len(r.Header.Values("X-Serverless-Authorization")) != 0 {
		return "", false
	}
	scheme, token, found := strings.Cut(values[0], " ")
	if !found || !strings.EqualFold(scheme, "bearer") || token == "" || strings.ContainsAny(token, " \t") {
		return "", false
	}
	identity, err := m.Keys.verify(ctx, token, m.Audience, m.Task, m.Scheduler)
	if err != nil {
		return "", false
	}
	var taskHeaders int
	for name := range r.Header {
		if strings.HasPrefix(strings.ToLower(name), "x-cloudtasks-") {
			taskHeaders++
		}
	}
	if identity == 1 {
		// The scheduler POSTs directly; Cloud Tasks headers would be spoofed.
		return "", taskHeaders == 0
	}
	names, queues := r.Header.Values("X-CloudTasks-TaskName"), r.Header.Values("X-CloudTasks-QueueName")
	_, queue, _ := strings.Cut(m.Queue, "/queues/")
	if len(names) != 1 || !wakeGeneration.MatchString(names[0]) || len(queues) != 1 || queues[0] != queue {
		return "", false
	}
	return names[0], true
}
