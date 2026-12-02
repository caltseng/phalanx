package httpapi

import (
	"context"
	"errors"
	"testing"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type healthStore struct {
	storage.Store
	err error
}

func (s healthStore) Health(context.Context) error { return s.err }

func TestHealthRetainsSQLiteEnvelopeAndReportsPostgresContention(t *testing.T) {
	for _, test := range []struct {
		err         error
		status      int
		body, retry string
	}{
		{nil, 200, `{"status":"ok"}`, ""},
		{errors.New("private driver diagnostic"), 503, `{"detail":"SQLite store unavailable"}`, ""},
		{&storage.Failure{Backend: "SQLite", Busy: true}, 503, `{"detail":"SQLite store unavailable"}`, ""},
		{&storage.Failure{Backend: "PostgreSQL"}, 503, `{"detail":"PostgreSQL store unavailable"}`, ""},
		{&storage.Failure{Backend: "PostgreSQL", Busy: true}, 503, `{"detail":"PostgreSQL store unavailable"}`, "1"},
	} {
		handler := &Handler{App: application.New(healthStore{err: test.err})}
		response := nativeRequest(handler, "GET", "/health", "", "", "")
		if response.Code != test.status || response.Body.String() != test.body || response.Header().Get("Retry-After") != test.retry {
			t.Error(response.Code, response.Body.String(), response.Header().Get("Retry-After"))
		}
	}
}
