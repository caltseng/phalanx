package application

import (
	"context"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

type backgroundLifetimeStore struct {
	storage.Store
	entered chan context.Context
}

func (s backgroundLifetimeStore) Read(ctx context.Context, _ func(storage.Tx) error) error {
	s.entered <- ctx
	<-ctx.Done()
	return ctx.Err()
}

func TestContainerBackgroundAdmissionAndServiceLifetimeAreSeparate(t *testing.T) {
	admission, stopAdmission := context.WithCancel(context.Background())
	defer stopAdmission()
	operations, stopOperations := context.WithCancel(context.Background())
	defer stopOperations()
	store := backgroundLifetimeStore{entered: make(chan context.Context, 2)}
	done := make(chan struct{})
	go func() {
		New(store).RunBackgroundOperations(admission, operations, slog.New(slog.NewTextHandler(io.Discard, nil)))
		close(done)
	}()
	first, second := <-store.entered, <-store.entered
	stopAdmission()
	if first.Err() != nil || second.Err() != nil {
		t.Fatal("shutdown admission cancelled dispatched jobs before drain")
	}
	stopOperations()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("service-owned jobs survived forced drain cancellation")
	}
	if len(store.entered) != 0 {
		t.Fatal("a new background batch was admitted during shutdown")
	}
}
