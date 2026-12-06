package postgres

import (
	"context"
	"database/sql"
	"errors"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

func TestContainerStatementTransactionAndPrecommitBounds(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	store, err := OpenContainer(context.Background(), dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	t.Run("statement timeout is five seconds", func(t *testing.T) {
		start := time.Now()
		err := store.transaction(context.Background(), true, func(txCtx context.Context, conn *sql.Conn) error {
			tx := newTx(txCtx, conn)
			if err := tx.SaveReceipt("container", "statement", "digest", "{}"); err != nil {
				return err
			}
			_, err := conn.ExecContext(txCtx, "SELECT pg_sleep(20)")
			return err
		})
		var failure *storage.Failure
		if !errors.As(err, &failure) || failure.Name != "POSTGRES_57014" ||
			time.Since(start) < 5*time.Second || time.Since(start) >= 6*time.Second {
			t.Fatal("statement not bounded at five seconds", time.Since(start), err)
		}
	})
	t.Run("total transaction timeout is six seconds", func(t *testing.T) {
		start := time.Now()
		err := store.transaction(context.Background(), true, func(txCtx context.Context, conn *sql.Conn) error {
			tx := newTx(txCtx, conn)
			if err := tx.SaveReceipt("container", "transaction", "digest", "{}"); err != nil {
				return err
			}
			if _, err := conn.ExecContext(txCtx, "SELECT pg_sleep(3.2)"); err != nil {
				return err
			}
			_, err := conn.ExecContext(txCtx, "SELECT pg_sleep(3.2)")
			return err
		})
		var unknown *storage.UnknownCommit
		if err == nil || errors.As(err, &unknown) || time.Since(start) < 6*time.Second || time.Since(start) >= 7*time.Second {
			t.Fatal("transaction not bounded at six seconds", time.Since(start), err)
		}
	})
	t.Run("cancel before commit is known rollback", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		err := store.Write(ctx, func(tx storage.Tx) error {
			if err := tx.SaveReceipt("container", "cancelled", "digest", "{}"); err != nil {
				return err
			}
			cancel()
			return nil
		})
		t.Run("lost commit acknowledgement reconciles original receipt", func(t *testing.T) {
			store.commit = func(ctx context.Context, conn *sql.Conn) error {
				if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
					return err
				}
				return context.Canceled
			}
			err := store.Write(context.Background(), func(tx storage.Tx) error {
				return tx.SaveReceipt("container", "unknown", "digest", "{ \"accepted\":true }\n")
			})
			store.commit = nil
			var unknown *storage.UnknownCommit
			if !errors.As(err, &unknown) {
				t.Fatal("lost acknowledgement falsely reported a rollback", err)
			}
			if err := store.Read(context.Background(), func(tx storage.Tx) error {
				receipt, err := tx.Receipt("container", "unknown")
				if receipt.Response != "{ \"accepted\":true }\n" {
					t.Error("original receipt not retained")
				}
				return err
			}); err != nil {
				t.Fatal(err)
			}
		})
		var unknown *storage.UnknownCommit
		if err == nil || errors.As(err, &unknown) {
			t.Fatal("known precommit cancellation mislabeled", err)
		}
	})
	for _, key := range []string{"statement", "transaction", "cancelled"} {
		if err := store.Read(context.Background(), func(tx storage.Tx) error {
			_, err := tx.Receipt("container", key)
			if !errors.Is(err, storage.ErrNotFound) {
				t.Error("interrupted mutation persisted", key, err)
			}
			return nil
		}); err != nil {
			t.Fatal("pool/lock did not recover", err)
		}
	}
}
