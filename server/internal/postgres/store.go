package postgres

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/sqlstore"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/stdlib"
)

const DefaultMaxConnections = 8
const AcquisitionTimeout = 4 * time.Second
const WriteLockKey int64 = 0x50484c5800000002
const StatementTimeout = 5 * time.Second
const TransactionTimeout = 6 * time.Second

type Store struct {
	db        *sql.DB
	set       []migration
	commit    func(context.Context, *sql.Conn) error
	container bool
}

var _ storage.Store = (*Store)(nil)

func Open(ctx context.Context, dsn string, maxConnections int) (*Store, error) {
	return open(ctx, dsn, maxConnections, false, nil)
}

func OpenContainer(ctx context.Context, dsn string, maxConnections int) (*Store, error) {
	return open(ctx, dsn, maxConnections, true, nil)
}

func open(ctx context.Context, dsn string, maxConnections int, container bool, tracer pgx.QueryTracer) (*Store, error) {
	if maxConnections < 1 {
		return nil, errors.New("PHALANX_PG_MAX_CONNECTIONS must be a positive integer")
	}
	config, err := ConnectionConfig(dsn)
	if err != nil {
		return nil, err
	}
	config.Tracer = tracer
	config.RuntimeParams["application_name"] = "phalanx-server"
	config.RuntimeParams["lock_timeout"] = "2s"
	if container {
		config.RuntimeParams["statement_timeout"] = StatementTimeout.String()
		config.RuntimeParams["transaction_timeout"] = TransactionTimeout.String()
	}
	db := stdlib.OpenDB(*config)
	db.SetMaxOpenConns(maxConnections)
	db.SetMaxIdleConns(maxConnections)
	set, err := migrationSet()
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	store := &Store{db: db, set: set, container: container}
	// Server version and encoding are fixed for the pool's lifetime.
	check, cancel := context.WithTimeout(ctx, AcquisitionTimeout)
	defer cancel()
	if err := CheckServer(check, db); err != nil {
		return nil, errors.Join(err, store.Close())
	}
	if err := store.Health(ctx); err != nil {
		return nil, errors.Join(err, store.Close())
	}
	return store, nil
}

func (s *Store) Close() error { return Diagnostic("close PostgreSQL pool", s.db.Close()) }

func (s *Store) Health(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, AcquisitionTimeout)
	defer cancel()
	err := s.Read(ctx, func(storage.Tx) error { return nil })
	var failure *storage.Failure
	if err != nil && !errors.As(err, &failure) {
		return &storage.Failure{Message: err.Error(), Backend: "PostgreSQL", Reason: "connection or schema check failed"}
	}
	return err
}

func (s *Store) Read(ctx context.Context, perform func(storage.Tx) error) error {
	return s.transaction(ctx, false, typed(perform))
}

func (s *Store) Write(ctx context.Context, perform func(storage.Tx) error) error {
	return s.transaction(ctx, true, typed(perform))
}

func typed(perform func(storage.Tx) error) func(context.Context, *sql.Conn) error {
	return func(ctx context.Context, conn *sql.Conn) error { return perform(newTx(ctx, conn)) }
}

func newTx(ctx context.Context, conn *sql.Conn) *sqlstore.Tx {
	return sqlstore.New(ctx, conn, sqlstore.Postgres, func(err error) error { return sqlError("PostgreSQL query", err) })
}

// DiscardConn closes conn's driver connection instead of returning it to the pool.
func DiscardConn(conn *sql.Conn) {
	_ = conn.Raw(func(any) error { return driver.ErrBadConn })
}

func (s *Store) transaction(ctx context.Context, write bool, perform func(context.Context, *sql.Conn) error) (result error) {
	if s.container {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, TransactionTimeout)
		defer cancel()
	}
	admission, cancel := context.WithTimeout(ctx, AcquisitionTimeout)
	conn, err := s.db.Conn(admission)
	cancel()
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return contention("connection acquisition exceeded four seconds")
		}
		return Diagnostic("acquire PostgreSQL connection", err)
	}
	locked, begun, uncertain := false, false, false
	defer func() {
		cleanupTimeout := AcquisitionTimeout
		if s.container {
			cleanupTimeout = 750 * time.Millisecond
		}
		parent := context.Background()
		bounded := storage.BoundedCleanup(ctx)
		if bounded {
			parent = ctx
		}
		cleanup, cancel := context.WithTimeout(parent, cleanupTimeout)
		defer cancel()
		if begun && !uncertain {
			if _, err := conn.ExecContext(cleanup, "ROLLBACK"); err != nil {
				uncertain = true
				result = errors.Join(result, Diagnostic("rollback PostgreSQL transaction", err))
			}
		}
		if locked && !uncertain {
			var released bool
			err := conn.QueryRowContext(cleanup, "SELECT pg_advisory_unlock_shared($1)", SchemaLockKey).Scan(&released)
			if err != nil || !released {
				uncertain = true
				result = errors.Join(result, errors.New("PostgreSQL schema unlock failed; discarded connection"))
			}
		}
		if uncertain {
			if bounded {
				_ = conn.Raw(func(raw any) error {
					// Close within the same budget before database/sql discards it.
					_ = raw.(*stdlib.Conn).Conn().Close(cleanup)
					return driver.ErrBadConn
				})
			} else {
				DiscardConn(conn)
			}
		}
		if err := conn.Close(); err != nil && !errors.Is(err, sql.ErrConnDone) {
			result = errors.Join(result, Diagnostic("release PostgreSQL connection", err))
		}
		result = storageError(result)
	}()
	// Session lock precedes BEGIN: a migration wait cannot freeze a stale
	// REPEATABLE READ snapshot. Every lock uses this one bounded pool, and
	// the connection's lock_timeout bounds each wait.
	if _, err := conn.ExecContext(ctx, "SELECT pg_advisory_lock_shared($1)", SchemaLockKey); err != nil {
		uncertain = true
		return sqlError("acquire PostgreSQL schema lock", err)
	}
	locked = true
	begin := "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
	if write {
		begin = "BEGIN ISOLATION LEVEL READ COMMITTED"
	}
	if _, err := conn.ExecContext(ctx, begin); err != nil {
		uncertain = true
		return sqlError("begin PostgreSQL transaction", err)
	}
	begun = true
	version, err := inspect(ctx, conn, s.set)
	if err != nil {
		return err
	}
	if !version.Compatible {
		return errors.New("PostgreSQL schema is incompatible; run explicit offline migration with the matching binary")
	}
	if write {
		if _, err := conn.ExecContext(ctx, "SELECT pg_advisory_xact_lock($1)", WriteLockKey); err != nil {
			return sqlError("acquire PostgreSQL write admission", err)
		}
	}
	if err := perform(ctx, conn); err != nil {
		return err
	}
	if s.container && ctx.Err() != nil {
		return Diagnostic("PostgreSQL operation interrupted before COMMIT", ctx.Err())
	}
	if write && s.commit != nil {
		err = s.commit(ctx, conn)
	} else {
		err = conn.Raw(func(raw any) error {
			// PostgreSQL answers COMMIT in an aborted transaction with a
			// successful ROLLBACK command tag. database/sql Exec hides that tag.
			tag, err := raw.(*stdlib.Conn).Conn().Exec(ctx, "COMMIT")
			if err == nil && tag.String() == "ROLLBACK" {
				return pgx.ErrTxCommitRollback
			}
			return err
		})
	}
	if err != nil {
		if errors.Is(err, pgx.ErrTxCommitRollback) {
			begun = false
			return &storage.Failure{Message: "PostgreSQL transaction was rolled back before COMMIT",
				Backend: "PostgreSQL", Name: "POSTGRES_25P02", Reason: "transaction aborted"}
		}
		var pgerr *pgconn.PgError
		if errors.As(err, &pgerr) && (pgerr.Code == "40001" || pgerr.Code == "40P01" ||
			pgerr.Code == "55P03" || pgerr.Code == "25P02" || strings.HasPrefix(pgerr.Code, "23")) {
			return sqlError("commit PostgreSQL transaction", err)
		}
		uncertain = true
		if write {
			return &storage.UnknownCommit{Backend: "PostgreSQL", Cause: Diagnostic("COMMIT acknowledgement", err)}
		}
		return Diagnostic("commit PostgreSQL read", err)
	}
	begun = false
	return nil
}

func contention(reason string) error {
	return &storage.Failure{Message: "PostgreSQL store busy: " + reason, Backend: "PostgreSQL", Reason: reason, Busy: true}
}

func sqlError(operation string, err error) error {
	if err == nil || errors.Is(err, sql.ErrNoRows) {
		return err
	}
	var pgerr *pgconn.PgError
	if errors.As(err, &pgerr) {
		return &storage.Failure{Message: Diagnostic(operation, err).Error(), Backend: "PostgreSQL",
			Name: "POSTGRES_" + pgerr.Code, Reason: "SQLSTATE " + pgerr.Code,
			Busy: pgerr.Code == "55P03" || pgerr.Code == "40P01" || pgerr.Code == "40001"}
	}
	return Diagnostic(operation, err)
}

func storageError(err error) error {
	if err == sql.ErrNoRows {
		return storage.ErrNotFound
	}
	if _, ok := err.(*pgconn.PgError); ok {
		return sqlError("PostgreSQL transaction", err)
	}
	return err
}
