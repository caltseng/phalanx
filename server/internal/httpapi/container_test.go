package httpapi

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type containerHealth struct {
	storage.Store
	entered chan context.Context
}

func (s containerHealth) Health(ctx context.Context) error {
	s.entered <- ctx
	<-ctx.Done()
	return ctx.Err()
}

func TestContainerServiceCancellationIsNotCallerDisconnect(t *testing.T) {
	operations, stop := context.WithCancel(context.Background())
	defer stop()
	admission, drain := context.WithCancel(context.Background())
	store := containerHealth{entered: make(chan context.Context, 1)}
	handler := &Handler{App: application.New(store), Operations: operations, Admission: admission}
	caller, disconnect := context.WithCancel(context.Background())
	r := httptest.NewRequest("GET", "/health", nil).WithContext(caller)
	done := make(chan struct{})
	go func() { handler.ServeHTTP(httptest.NewRecorder(), r); close(done) }()
	ctx := <-store.entered
	disconnect()
	if ctx.Err() != nil {
		t.Fatal("caller disconnect cancelled accepted service work")
	}
	drain()
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, httptest.NewRequest("GET", "/health", nil))
	if w.Code != 503 || w.Header().Get("Retry-After") != "1" {
		t.Fatal("shutdown admitted new work", w.Code)
	}
	if ctx.Err() != nil {
		t.Fatal("admission stop skipped the graceful drain")
	}
	stop()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("service shutdown failed to cancel detached operation")
	}
}

func TestContainerProxyLoopbackNeverGrantsTokenlessWrites(t *testing.T) {
	handler := ProxyHeaders(&Handler{}, "127.0.0.1")
	for _, path := range []string{"/v1/items", "/operator/api/items"} {
		for _, host := range []string{"127.0.0.1:8080", "localhost:8080", "forged.example"} {
			r := httptest.NewRequest(http.MethodPost, "http://"+host+path, strings.NewReader(`{"repository_id":"fixture","goal":"forged"}`))
			r.RemoteAddr = "127.0.0.1:12345"
			r.Header.Set("Origin", "http://"+host)
			r.Header.Set("Forwarded", "for=127.0.0.1;host=localhost;proto=https")
			r.Header.Set("X-Forwarded-For", "127.0.0.1")
			r.Header.Set("X-Forwarded-Host", "localhost:8080")
			r.Header.Set("X-Forwarded-Proto", "https")
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r)
			if w.Code != 401 {
				t.Fatal("proxy/forged headers granted authority", path, host, w.Code)
			}
		}
	}
}
