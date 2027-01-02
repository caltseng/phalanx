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
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestTransactionErrorTranslationPreservesCommitOutcome(t *testing.T) {
	raw := &pgconn.PgError{Code: "57014", Message: "private statement detail"}
	var failure *storage.Failure
	if err := storageError(raw); !errors.As(err, &failure) || failure.Name != "POSTGRES_57014" ||
		strings.Contains(err.Error(), raw.Message) {
		t.Fatal("raw transaction failure escaped classification or redaction", err)
	}
	unknown := &storage.UnknownCommit{Backend: "PostgreSQL", Cause: raw}
	if err := storageError(unknown); err != unknown {
		t.Fatal("commit uncertainty was replaced with a known failure", err)
	}
}

func TestTransactionStatementBudget(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	counter := &statementCounter{}
	store, err := open(ctx, dsn, 1, false, counter)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	counter.count.Store(0)
	if err := store.Read(ctx, func(storage.Tx) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if count := counter.count.Load(); count == 0 || count > 5 {
		t.Fatalf("read transaction issued %d statements; budget is 5", count)
	}
}

type statementCounter struct{ count atomic.Int64 }

func (c *statementCounter) TraceQueryStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryStartData) context.Context {
	c.count.Add(1)
	return ctx
}

func (c *statementCounter) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}

type schemaUnlockTracer struct {
	onUnlock func(context.Context, uint32)
}

func (t *schemaUnlockTracer) TraceQueryStart(ctx context.Context, conn *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	if t.onUnlock != nil && strings.HasPrefix(data.SQL, "SELECT pg_advisory_unlock_shared(") {
		t.onUnlock(ctx, conn.PgConn().PID())
	}
	return ctx
}

func (*schemaUnlockTracer) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}

func TestBoundedCleanupDiscardsConnectionAfterCancellation(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	trace := &schemaUnlockTracer{}
	store, err := open(context.Background(), dsn, 1, true, trace)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = store.Close() })
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	var discarded, replacement uint32
	trace.onUnlock = func(cleanup context.Context, pid uint32) {
		discarded = pid
		cancel()
		if !errors.Is(cleanup.Err(), context.Canceled) {
			t.Error("schema unlock outlived the producer context")
		}
	}
	err = store.Write(storage.WithBoundedCleanup(ctx), func(storage.Tx) error { return nil })
	if discarded == 0 || err == nil || !strings.Contains(err.Error(), "schema unlock failed") {
		t.Fatalf("interrupted cleanup did not fail: pid=%d err=%v", discarded, err)
	}
	trace.onUnlock = func(_ context.Context, pid uint32) { replacement = pid }
	if err := store.Health(context.Background()); err != nil || replacement == 0 || replacement == discarded {
		t.Fatalf("pool reused an uncertain connection: old=%d new=%d err=%v", discarded, replacement, err)
	}
}

func TestRealPostgresContentionClassificationAndRecovery(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	store, err := Open(ctx, dsn, 2)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	exec(t, db, "CREATE TABLE phalanx.pg06_lock (id bigint PRIMARY KEY, value bigint NOT NULL)")
	exec(t, db, "INSERT INTO phalanx.pg06_lock VALUES (1,0),(2,0)")
	requireBusy := func(err error, code string) {
		t.Helper()
		translated := err
		if !storage.IsFailure(err) {
			translated = sqlError("synthetic contention", err)
		}
		var failure *storage.Failure
		if !storage.IsBusy(translated) || !errors.As(translated, &failure) || failure.Name != "POSTGRES_"+code {
			t.Fatalf("real SQLSTATE %s was not retained as retryable: %v", code, translated)
		}
		var unknown *storage.UnknownCommit
		if errors.As(translated, &unknown) {
			t.Fatal("known contention classified as unknown commit")
		}
	}
	t.Run("schema lock timeout discards connection then recovers", func(t *testing.T) {
		blocker, err := db.BeginTx(ctx, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer blocker.Rollback()
		if _, err := blocker.ExecContext(ctx, "SELECT pg_advisory_xact_lock($1)", SchemaLockKey); err != nil {
			t.Fatal(err)
		}
		start := time.Now()
		err = store.Write(ctx, func(storage.Tx) error { t.Error("schema-blocked callback ran"); return nil })
		requireBusy(err, "55P03")
		if elapsed := time.Since(start); elapsed < time.Second || elapsed > 4*time.Second {
			t.Fatal("schema admission was not bounded", elapsed)
		}
		if err := blocker.Rollback(); err != nil {
			t.Fatal(err)
		}
		if err := store.Health(ctx); err != nil {
			t.Fatal("schema-timeout connection leaked", err)
		}
	})
	t.Run("real serialization failure", func(t *testing.T) {
		stale, err := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead})
		if err != nil {
			t.Fatal(err)
		}
		defer stale.Rollback()
		var before int
		if err := stale.QueryRowContext(ctx, "SELECT value FROM phalanx.pg06_lock WHERE id=1").Scan(&before); err != nil {
			t.Fatal(err)
		}
		exec(t, db, "UPDATE phalanx.pg06_lock SET value=value+1 WHERE id=1")
		_, err = stale.ExecContext(ctx, "UPDATE phalanx.pg06_lock SET value=value+1 WHERE id=1")
		requireBusy(err, "40001")
	})
	t.Run("real deadlock with ordered barriers", func(t *testing.T) {
		first, err := db.BeginTx(ctx, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer first.Rollback()
		second, err := db.BeginTx(ctx, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer second.Rollback()
		for i, tx := range []*sql.Tx{first, second} {
			if _, err := tx.ExecContext(ctx, "SET LOCAL deadlock_timeout='100ms'"); err != nil {
				t.Fatal(err)
			}
			if _, err := tx.ExecContext(ctx, "UPDATE phalanx.pg06_lock SET value=value+1 WHERE id=$1", i+1); err != nil {
				t.Fatal(err)
			}
		}
		result := make(chan error, 2)
		for i, tx := range []*sql.Tx{first, second} {
			go func() {
				_, err := tx.ExecContext(ctx, "UPDATE phalanx.pg06_lock SET value=value+1 WHERE id=$1", 2-i)
				result <- err
			}()
		}
		one, two := <-result, <-result
		if (one == nil) == (two == nil) {
			t.Fatalf("expected exactly one deadlock victim: %v / %v", one, two)
		}
		if one != nil {
			requireBusy(one, "40P01")
		} else {
			requireBusy(two, "40P01")
		}
	})
	if err := store.Write(ctx, func(tx storage.Tx) error {
		return tx.SaveReceipt("pg06", "after-contention", "digest", `{"recovered":true}`)
	}); err != nil {
		t.Fatal("pool did not recover", err)
	}
	if stats := store.db.Stats(); stats.OpenConnections > 2 || stats.InUse != 0 {
		t.Fatal("connections leaked after contention", stats)
	}
}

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
		err := store.transaction(ctx, false, func(txCtx context.Context, conn *sql.Conn) error {
			tx := newTx(txCtx, conn)
			var isolation, readOnly string
			if err := conn.QueryRowContext(ctx, "SHOW transaction_isolation").Scan(&isolation); err != nil {
				return err
			}
			if err := conn.QueryRowContext(ctx, "SHOW transaction_read_only").Scan(&readOnly); err != nil {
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
		err := store.transaction(ctx, true, func(txCtx context.Context, conn *sql.Conn) error {
			tx := newTx(txCtx, conn)
			if err := tx.SaveReceipt("lost", "original-key", "digest", "{}"); err != nil {
				return err
			}
			var pid int
			if err := conn.QueryRowContext(ctx, "SELECT pg_backend_pid()").Scan(&pid); err != nil {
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

func TestHostMergeRecords(t *testing.T) {
	db, dsn := fixture(t)
	initialize(t, db)
	ctx := context.Background()
	store, err := Open(ctx, dsn, 1)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	grant := storage.MergeAuthorization{ID: "grant", Scope: "runtime", Subject: "codex", GrantedBy: "owner", GrantedAt: queryTime}
	request := storage.MergeRequest{ID: "merge", ExecutionID: "execution", ItemID: "item", PRURL: "https://github.com/example/repo/pull/1",
		Head: "head", Status: "requested", RequestedAt: queryTime, UpdatedAt: queryTime}
	if err := store.Write(ctx, func(tx storage.Tx) error {
		if err := seedQueries(tx); err != nil {
			return err
		}
		if err := tx.InsertMergeAuthorization(grant); err != nil {
			return err
		}
		return tx.InsertMergeRequest(request)
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.Write(ctx, func(tx storage.Tx) error {
		active, err := tx.ActiveMergeAuthorization("runtime", "codex")
		if err != nil || active == nil || *active != grant {
			t.Fatal("active authorization", active, err)
		}
		open, err := tx.OpenMergeRequests("")
		if err != nil || len(open) != 1 || open[0] != request {
			t.Fatal("open requests", open, err)
		}
		request.Status, request.AuthorizationID, request.CaptainID = "started", ptr("grant"), ptr("captain")
		if err := tx.UpdateMergeRequest(request); err != nil {
			return err
		}
		latest, err := tx.LatestMergeRequest("execution")
		if err != nil || latest == nil || latest.Status != "started" || *latest.AuthorizationID != "grant" {
			t.Fatal("latest request", latest, err)
		}
		if open, err = tx.OpenMergeRequests("execution"); err != nil || len(open) != 1 {
			t.Fatal("started request", open, err)
		}
		if stored, err := tx.MergeRequest("merge"); err != nil || stored == nil || *stored.CaptainID != "captain" {
			t.Fatal("stored request", stored, err)
		}
		if err := tx.WithdrawMergeAuthorization("grant", "owner", queryTime); err != nil {
			return err
		}
		if active, err = tx.ActiveMergeAuthorization("runtime", "codex"); err != nil || active != nil {
			t.Fatal("withdrawn authorization is still active", active, err)
		}
		all, err := tx.MergeAuthorizations(10)
		if err != nil || len(all) != 1 || *all[0].WithdrawnBy != "owner" {
			t.Fatal("authorization history", all, err)
		}
		execution, err := tx.Execution("item", "execution")
		if err != nil {
			return err
		}
		if err := tx.AppendAuditEvent(execution, "stop_probe", `{"reason":"stop"}`, queryTime); err != nil {
			return err
		}
		if execution, err = tx.Execution("item", "execution"); err != nil {
			return err
		}
		if err := tx.AppendAuditEvent(execution, "host_merge", `{"head":"head"}`, queryTime); err != nil {
			return err
		}
		details, err := tx.StopIntentDetails("execution")
		if err != nil || !strings.Contains(details, "stop") {
			t.Fatal("stop intent", details, err)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}
