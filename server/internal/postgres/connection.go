package postgres

import (
	"context"
	"database/sql"
	"strconv"
	"strings"
)

// Logical strings are bytea, not PostgreSQL text. Keep SQL NULL distinct from
// empty bytes and bind booleans to the schema's checked bigint 0/1 columns.
func parameters(values []any) []any {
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
	return result
}

// Typed queries construct optional clauses before binding. Only placeholders
// outside SQL literals are numbered; this does not translate SQL dialects.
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

type connection struct{ *sql.Conn }
type row struct{ *sql.Row }
type rows struct{ *sql.Rows }

func (c *connection) ExecContext(ctx context.Context, query string, args ...any) (sql.Result, error) {
	result, err := c.Conn.ExecContext(ctx, bind(query), parameters(args)...)
	return result, sqlError("execute PostgreSQL mutation", err)
}

func (c *connection) QueryRowContext(ctx context.Context, query string, args ...any) *row {
	return &row{c.Conn.QueryRowContext(ctx, bind(query), parameters(args)...)}
}

func (c *connection) QueryContext(ctx context.Context, query string, args ...any) (*rows, error) {
	result, err := c.Conn.QueryContext(ctx, bind(query), parameters(args)...)
	if err != nil {
		return nil, sqlError("query PostgreSQL records", err)
	}
	return &rows{result}, nil
}

func (r *row) Scan(values ...any) error {
	return sqlError("decode PostgreSQL record", r.Row.Scan(values...))
}

func (r *rows) Scan(values ...any) error {
	return sqlError("decode PostgreSQL records", r.Rows.Scan(values...))
}

func (r *rows) Err() error { return sqlError("read PostgreSQL records", r.Rows.Err()) }
