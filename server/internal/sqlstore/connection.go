// Package sqlstore implements the typed queries shared by both SQL backends.
// The backend retains ownership of admission, transactions and driver errors.
package sqlstore

import (
	"context"
	"database/sql"
	"strconv"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

type Dialect uint8

const (
	SQLite Dialect = iota
	Postgres
)

type Tx struct {
	conn *connection
	ctx  context.Context
}

var _ storage.Tx = (*Tx)(nil)

func New(ctx context.Context, conn *sql.Conn, dialect Dialect, translate func(error) error) *Tx {
	return &Tx{ctx: ctx, conn: &connection{Conn: conn, dialect: dialect, translate: translate}}
}

func (tx *Tx) sql(sqlite, postgres string) string {
	if tx.conn.dialect == Postgres {
		return postgres
	}
	return sqlite
}

func (tx *Tx) text(value string) string {
	literal := "'" + strings.ReplaceAll(value, "'", "''") + "'"
	return tx.sql(literal, "bytes("+literal+")")
}

func (tx *Tx) json(column string, path ...string) string {
	if tx.conn.dialect == SQLite {
		return "json_extract(" + column + ",'$." + strings.Join(path, ".") + "')"
	}
	return "bytes(json_compact(" + column + "::json #> '{" + strings.Join(path, ",") + "}'))"
}

func (tx *Tx) aggregateText(function, column string) string {
	return tx.sql(function+"("+column+")", "bytes("+function+"(convert_from("+column+",'UTF8') COLLATE \"C\"))")
}

func (tx *Tx) lower(column string) string {
	return tx.sql("lower("+column+")", "bytes(lower(convert_from("+column+",'UTF8') COLLATE \"C\"))")
}

func (tx *Tx) ordinal() string { return tx.sql("rowid", "insertion_order") }

func (tx *Tx) jsonStrings() string {
	return tx.sql("SELECT value FROM json_each(?)",
		"SELECT bytes(value) FROM json_array_elements_text(?::text::json)")
}

type connection struct {
	*sql.Conn
	dialect   Dialect
	translate func(error) error
}

func (c *connection) error(err error) error {
	if err == sql.ErrNoRows {
		return storage.ErrNotFound
	}
	return c.translate(err)
}

func (c *connection) bind(query string, values []any) (string, []any) {
	if c.dialect == SQLite {
		return query, values
	}
	result := make([]any, len(values))
	for i, value := range values {
		switch value := value.(type) {
		case string:
			result[i] = []byte(value)
		case *string:
			if value != nil {
				result[i] = []byte(*value)
			}
		case bool:
			result[i] = int64(0)
			if value {
				result[i] = int64(1)
			}
		default:
			result[i] = value
		}
	}
	return bind(query), result
}

// Queries construct optional clauses before binding. Only placeholders outside
// SQL literals are numbered; dialect-specific SQL is selected explicitly.
func bind(query string) string {
	var out strings.Builder
	quoted, index := false, 0
	for _, ch := range query {
		if ch == '\'' {
			quoted = !quoted
		}
		if ch == '?' && !quoted {
			index++
			out.WriteByte('$')
			out.WriteString(strconv.Itoa(index))
		} else {
			out.WriteRune(ch)
		}
	}
	return out.String()
}

type row struct {
	*sql.Row
	conn *connection
}

type rows struct {
	*sql.Rows
	conn *connection
}

func (c *connection) ExecContext(ctx context.Context, query string, args ...any) (sql.Result, error) {
	query, args = c.bind(query, args)
	result, err := c.Conn.ExecContext(ctx, query, args...)
	return result, c.error(err)
}

func (c *connection) QueryRowContext(ctx context.Context, query string, args ...any) *row {
	query, args = c.bind(query, args)
	return &row{Row: c.Conn.QueryRowContext(ctx, query, args...), conn: c}
}

func (c *connection) QueryContext(ctx context.Context, query string, args ...any) (*rows, error) {
	query, args = c.bind(query, args)
	result, err := c.Conn.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, c.error(err)
	}
	return &rows{Rows: result, conn: c}, nil
}

func (r *row) Scan(values ...any) error {
	return r.conn.error(r.Row.Scan(values...))
}

func (r *rows) Scan(values ...any) error {
	return r.conn.error(r.Rows.Scan(values...))
}

func (r *rows) Err() error { return r.conn.error(r.Rows.Err()) }

func (r *rows) Close() error { return r.conn.error(r.Rows.Close()) }
