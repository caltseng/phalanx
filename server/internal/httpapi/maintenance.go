package httpapi

import (
	"context"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strings"
	"sync/atomic"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/storage"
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
	External   bool          // enable ordinary request producers
	startup    atomic.Bool
}

func (m *MaintenanceReceiver) HintStartup() { m.startup.Store(true) }

func (h *Handler) maintenanceProducer(r *http.Request, w http.ResponseWriter) (*http.Request, http.ResponseWriter) {
	ctx, hint := storage.CollectMaintenanceHint(r.Context())
	m := h.Maintenance
	return r.WithContext(ctx), &maintenanceResponse{ResponseWriter: w, before: func() {
		if !m.startup.Swap(false) && !hint.Load() {
			return
		}
		wake, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
		defer cancel()
		if h.Operations != nil {
			defer context.AfterFunc(h.Operations, cancel)()
			if h.Operations.Err() != nil {
				return
			}
		}
		if err := h.App.PublishMaintenanceHint(wake, m.Dispatcher); err != nil && h.Logger != nil {
			h.Logger.Error("Maintenance producer handoff failed", "error", err)
		}
	}}
}

// Delay only the first response write, not the body or its streaming flushes.
type maintenanceResponse struct {
	http.ResponseWriter
	before func()
}

func (w *maintenanceResponse) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *maintenanceResponse) start() {
	if before := w.before; before != nil {
		w.before = nil
		before()
	}
}

func (w *maintenanceResponse) WriteHeader(status int) {
	w.start()
	w.ResponseWriter.WriteHeader(status)
}

func (w *maintenanceResponse) Write(data []byte) (int, error) {
	w.start()
	return w.ResponseWriter.Write(data)
}

func (w *maintenanceResponse) FlushError() error {
	w.start()
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func (w *maintenanceResponse) Flush() { _ = w.FlushError() }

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
	startup := m.startup.Swap(false)
	err := h.App.ServeMaintenanceWake(ctx, application.MaintenanceWake{Generation: generation,
		Startup: startup, Admission: h.Admission, Reserve: maintenanceReserve, UnitTimeout: maintenanceUnitTimeout}, m.Dispatcher)
	if err != nil {
		if startup {
			m.HintStartup()
		}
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
