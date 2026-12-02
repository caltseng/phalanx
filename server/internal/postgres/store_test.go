package postgres

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestRuntimePoolLocksSnapshotsAndCommitRecovery(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	ctx := context.Background()
	store, err := Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	peer, err := Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { peer.Close() })
	if _, err := Open(ctx, dsn, 0); err == nil {
		t.Fatal("zero connection cap accepted")
	}

	t.Run("pool cap exhaustion and recovery including health", func(t *testing.T) {
		connection, err := store.db.Conn(ctx)
		if err != nil {
			t.Fatal(err)
		}
		start := time.Now()
		err = store.Write(ctx, func(storage.Tx) error { t.Error("callback ran without capacity"); return nil })
		if !storage.IsBusy(err) || time.Since(start) > 5*time.Second || time.Since(start) < 3*time.Second {
			t.Errorf("bounded admission: %v after %v", err, time.Since(start))
		}
		start = time.Now()
		if err := store.Health(ctx); err == nil || time.Since(start) > 5*time.Second {
			t.Error("health bypassed bounded pool", err)
		}
		if stats := store.db.Stats(); stats.OpenConnections != 1 || stats.MaxOpenConnections != 1 {
			t.Error("physical pool cap", stats.OpenConnections, stats.MaxOpenConnections)
		}
		var physical int
		if err := db.QueryRow(`SELECT count(*) FROM pg_stat_activity
			WHERE datname=current_database() AND application_name='phalanx-server'`).Scan(&physical); err != nil || physical > 2 {
			t.Error("uncounted physical runtime connections across the two capped stores", physical, err)
		}
		connection.Close()
		if err := store.Health(ctx); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("repeatable read and serialized fresh writes", func(t *testing.T) {
		if err := store.Write(ctx, func(tx storage.Tx) error { return tx.Register("snapshot", "https://example.test/one", queryTime) }); err != nil {
			t.Fatal(err)
		}
		err := store.Read(ctx, func(tx storage.Tx) error {
			concrete := tx.(*Tx)
			var isolation, readOnly string
			if err := concrete.conn.QueryRowContext(ctx, "SHOW transaction_isolation").Scan(&isolation); err != nil {
				return err
			}
			if err := concrete.conn.QueryRowContext(ctx, "SHOW transaction_read_only").Scan(&readOnly); err != nil {
				return err
			}
			if isolation != "repeatable read" || readOnly != "on" {
				t.Error(isolation, readOnly)
			}
			first, err := tx.Repositories()
			if err != nil {
				return err
			}
			if err := peer.Write(ctx, func(tx storage.Tx) error { return tx.Register("peer", "https://example.test/two", queryTime) }); err != nil {
				return err
			}
			second, err := tx.Repositories()
			if len(first) != len(second) {
				t.Error("read snapshot changed")
			}
			if _, err := Admin(ctx, db, "migrate"); err == nil {
				t.Error("DDL admitted during runtime schema session lock")
			}
			return err
		})
		if err != nil {
			t.Fatal(err)
		}

		entered, release, done := make(chan struct{}), make(chan struct{}), make(chan error, 1)
		go func() {
			done <- store.Write(ctx, func(tx storage.Tx) error {
				if err := tx.Register("before-lock-release", "https://example.test/three", queryTime); err != nil {
					return err
				}
				close(entered)
				<-release
				return nil
			})
		}()
		<-entered
		start := time.Now()
		err = peer.Write(ctx, func(storage.Tx) error { t.Error("contending callback ran"); return nil })
		if !storage.IsBusy(err) || time.Since(start) < time.Second || time.Since(start) > 3*time.Second {
			t.Error("two-second global write admission", err, time.Since(start))
		}
		// The retry starts before the first writer commits; its domain reads
		// must observe that commit, not a pre-admission snapshot.
		observed := make(chan error, 1)
		go func() {
			observed <- peer.Write(ctx, func(tx storage.Tx) error { _, err := tx.Repository("before-lock-release"); return err })
		}()
		close(release)
		if err := <-done; err != nil {
			t.Fatal(err)
		}
		if err := <-observed; err != nil {
			t.Fatal("stale pre-lock snapshot", err)
		}
	})

	t.Run("unknown commit reconciles original exact receipt once", func(t *testing.T) {
		var callbacks atomic.Int32
		body := "{ \"unicode\" : \"\\u0000🚀\", \"number\" : 1e0 }\n"
		store.commit = func(ctx context.Context, conn *sql.Conn) error {
			if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
				return err
			}
			return errors.New("synthetic lost acknowledgement secret://must-not-appear")
		}
		err := store.Write(ctx, func(tx storage.Tx) error {
			callbacks.Add(1)
			return tx.SaveReceipt("unknown", "original-key", "digest", body)
		})

		store.commit = nil
		var unknown *storage.UnknownCommit
		if !errors.As(err, &unknown) || strings.Contains(err.Error(), "secret") || callbacks.Load() != 1 {
			t.Fatal("commit was replayed, mislabeled or leaked", err, callbacks.Load())
		}
		if err := peer.Read(ctx, func(tx storage.Tx) error {
			receipt, err := tx.Receipt("unknown", "original-key")
			if receipt.Response != body {
				t.Error("receipt bytes changed")
			}
			return err
		}); err != nil {
			t.Fatal(err)
		}
		if err := store.Health(ctx); err != nil {
			t.Fatal("discarded connection did not recover", err)
		}
	})

	t.Run("aborted transaction cannot report successful COMMIT", func(t *testing.T) {
		err := store.Write(ctx, func(tx storage.Tx) error {
			if err := tx.SaveReceipt("abort", "one", "digest", "{}"); err != nil {
				return err
			}
			if err := tx.SaveReceipt("abort", "one", "digest", "{}"); err == nil {
				t.Error("duplicate key unexpectedly accepted")
			}
			return nil
		})
		var unknown *storage.UnknownCommit
		if err == nil || errors.As(err, &unknown) {
			t.Fatal("known rollback mislabeled", err)
		}
		if err := store.Read(ctx, func(tx storage.Tx) error {
			_, err := tx.Receipt("abort", "one")
			if err != storage.ErrNotFound {
				t.Error("aborted receipt survived", err)
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("connection loss before commit leaves rollback and no receipt", func(t *testing.T) {
		err := store.Write(ctx, func(tx storage.Tx) error {
			if err := tx.SaveReceipt("lost", "original-key", "digest", "{}"); err != nil {
				return err
			}
			var pid int
			if err := tx.(*Tx).conn.QueryRowContext(ctx, "SELECT pg_backend_pid()").Scan(&pid); err != nil {
				return err
			}
			var killed bool
			if err := db.QueryRow("SELECT pg_terminate_backend($1)", pid).Scan(&killed); err != nil || !killed {
				return fmt.Errorf("cannot terminate own backend")
			}
			return nil
		})
		var unknown *storage.UnknownCommit
		if !errors.As(err, &unknown) {
			t.Fatal("connection loss was not unknown", err)
		}
		if err := peer.Read(ctx, func(tx storage.Tx) error {
			_, err := tx.Receipt("lost", "original-key")
			if !errors.Is(err, storage.ErrNotFound) {
				t.Errorf("uncommitted receipt survived: %v", err)
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	})

	t.Run("schema compatibility rechecked and unlock after panic", func(t *testing.T) {
		func() {
			defer func() {
				if recover() == nil {
					t.Error("panic swallowed")
				}
			}()
			_ = store.Write(ctx, func(storage.Tx) error { panic("test") })
		}()
		if _, err := Admin(ctx, db, "migrate"); err != nil {
			t.Fatal("leaked schema lock", err)
		}
		exec(t, db, "UPDATE phalanx.schema_migrations SET checksum=repeat('0',64) WHERE version=$1", SchemaVersion)
		if err := store.Health(ctx); err == nil || !strings.Contains(err.Error(), "checksum") {
			t.Error("incompatible next operation accepted", err)
		}
		set, _ := migrationSet()
		exec(t, db, "UPDATE phalanx.schema_migrations SET checksum=$1 WHERE version=$2", set[len(set)-1].checksum, SchemaVersion)
		if err := store.Health(ctx); err != nil {
			t.Fatal(err)
		}
	})
}
