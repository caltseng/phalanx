package sqlite

import (
	"context"
	"database/sql"
	"testing"

	"github.com/caltseng/phalanx/server/internal/testdb"
)

func BenchmarkStore(b *testing.B) {
	path, db := testdb.New(b)
	if err := db.Close(); err != nil {
		b.Fatal(err)
	}
	store, err := Open(path)
	if err != nil {
		b.Fatal(err)
	}
	b.Cleanup(func() {
		if err := store.Close(); err != nil {
			b.Error(err)
		}
	})
	ctx := context.Background()
	read := func(txCtx context.Context, conn *sql.Conn) error {
		var count int
		return conn.QueryRowContext(txCtx, "SELECT count(*) FROM repositories").Scan(&count)
	}
	for _, workload := range []struct {
		name string
		run  func() error
	}{
		{"Health", func() error { return store.Health(ctx) }},
		{"Read", func() error { return store.readTransaction(ctx, read) }},
		{"Write", func() error {
			return store.writeTransaction(ctx, func(txCtx context.Context, conn *sql.Conn) error {
				_, err := conn.ExecContext(txCtx, "UPDATE dispatch_settings SET paused = paused")
				return err
			})
		}},
	} {
		b.Run(workload.name, func(b *testing.B) {
			b.ReportAllocs()
			for b.Loop() {
				if err := workload.run(); err != nil {
					b.Fatal(err)
				}
			}
		})
	}
	b.Run("ParallelRead", func(b *testing.B) {
		b.ReportAllocs()
		b.RunParallel(func(pb *testing.PB) {
			for pb.Next() {
				if err := store.readTransaction(ctx, read); err != nil {
					b.Error(err)
					return
				}
			}
		})
	})
}
