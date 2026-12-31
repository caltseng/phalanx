//go:build flagprofile

package postgres

import (
	"context"
	"fmt"
	"os"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/postgres/pgtest"
)

func TestFlagHistoryProfile(t *testing.T) {
	bin := os.Getenv("PHALANX_FLAG_PROFILE_PG_BIN")
	if bin == "" {
		t.Fatal("set PHALANX_FLAG_PROFILE_PG_BIN to profile against a disposable PostgreSQL cluster")
	}
	cluster := pgtest.StartCluster(t, bin, "flag_fixture", 24, "", func(string) string {
		return "\nshared_preload_libraries='pg_stat_statements'\n"
	})
	ctx := context.Background()
	dsn := cluster.URL("flag_fixture", cluster.Password).String()
	db, err := OpenAdmin(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err := Admin(ctx, db, "initialize"); err != nil {
		t.Fatal(err)
	}
	store, err := Open(ctx, dsn, 8)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	exec := func(statement string) {
		t.Helper()
		if _, err := db.ExecContext(ctx, statement); err != nil {
			t.Fatal(err)
		}
	}
	exec(`CREATE EXTENSION pg_stat_statements WITH SCHEMA public`)
	exec(`SET search_path=phalanx,public`)
	exec(`INSERT INTO repositories(id,remote,created_at)
		VALUES (bytes('fixture'),bytes('https://example.invalid/synthetic'),bytes('2026-01-01T00:00:00.000000+00:00'))`)
	exec(`INSERT INTO captains(id,session_ref,charter_revision,state,created_at,heartbeat_at,sessions_json)
		VALUES (bytes('fixture'),bytes('captain-session'),bytes('charter'),bytes('active'),
		bytes('2026-01-01T00:00:00.000000+00:00'), bytes('2026-02-01T00:00:00.000000+00:00'),
		'[{"id":"archive-1","name":"Archived","first_seen":"2026-01-01T00:00:00.000000+00:00"}]')`)
	exec(`INSERT INTO session_archives(session_id,outcome,reason,reported_by,updated_at)
		SELECT bytes('archive-'||i),bytes('archived'),bytes('fixture'),bytes('fixture'),bytes('2026-01-01T00:00:00.000000+00:00')
		FROM generate_series(1,20000) i`)
	seed := func(first, last int, active bool) {
		t.Helper()
		exec(fmt.Sprintf(`INSERT INTO work_items(id,repository_id,request_json,created_at)
			SELECT bytes('item-'||i),bytes('fixture'),'{}',bytes('2026-01-01T00:00:00.000000+00:00')
			FROM generate_series(%d,%d) i`, first, last))
		state := `{"stage":"delivery","status":"completed","publication_mode":"ready","target":"checked_in","final_output":{"merge_commit":"abc"}}`
		if active {
			state = `{"stage":"delivery","status":"running","publication_mode":"ready","target":"checked_in","final_output":null}`
		}
		exec(fmt.Sprintf(`INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at)
			SELECT bytes('exec-'||i),bytes('item-'||i),1,'%s',
			bytes('2026-01-01T00:00:00.000000+00:00'),bytes('2026-01-01T00:00:00.000000+00:00')
			FROM generate_series(%d,%d) i`, state, first, last))
		exec(fmt.Sprintf(`INSERT INTO github_observations(execution_id,pr_url,head_sha,digest,version,observed_at,last_observed_at,observation_json)
			SELECT bytes('exec-'||i),bytes('https://example.invalid/pr/'||i),bytes('abc'),bytes('digest-'||j),1,
			bytes('2026-01-01T00:00:0'||j||'.000000+00:00'),bytes('2026-01-01T00:00:0'||j||'.000000+00:00'),
			CASE WHEN %t THEN '{"pr":{"url":"https://example.invalid/pr","state":"open","base_ref":"main","head_sha":"abc"},"target_base":"main"}'
			ELSE '{"deployment":{"state":"'||CASE WHEN i%%1000=0 THEN 'failed' WHEN i%%1000=1 THEN 'pending'
			WHEN j=1 THEN 'pending' ELSE 'deployed' END||'","check_name":"deploy","commit":"abc"}}' END
			FROM generate_series(%d,%d) i CROSS JOIN generate_series(1,4) j`, active, first, last))
	}
	seed(1, 10000, false)
	app := application.New(store)
	app.Clock = func() time.Time { return time.Date(2026, 2, 1, 0, 0, 0, 0, time.UTC) }
	for _, workload := range []struct {
		name        string
		concurrency int
		flagCount   int
	}{{"quiet", 1, 20}, {"busy", 8, 420}} {
		t.Run(workload.name, func(t *testing.T) {
			if workload.concurrency > 1 {
				seed(10001, 10400, true)
			}
			exec(`ANALYZE`)
			read := func() error {
				raw, err := app.Flags(ctx)
				if err != nil {
					return err
				}
				flags := raw.(map[string]any)["flags"].([]application.FlagView)
				if len(flags) != workload.flagCount {
					return fmt.Errorf("got %d flags, want %d", len(flags), workload.flagCount)
				}
				return nil
			}
			if err := read(); err != nil {
				t.Fatal(err)
			}
			exec(`SELECT public.pg_stat_statements_reset()`)
			const samples = 48
			durations := make([]time.Duration, samples)
			start := time.Now()
			for base := 0; base < samples; base += workload.concurrency {
				results := make(chan error, workload.concurrency)
				for i := base; i < base+workload.concurrency; i++ {
					go func(i int) {
						begin := time.Now()
						err := read()
						durations[i] = time.Since(begin)
						results <- err
					}(i)
				}
				for range workload.concurrency {
					if err := <-results; err != nil {
						t.Fatal(err)
					}
				}
			}
			throughput := samples / time.Since(start).Seconds()
			sort.Slice(durations, func(i, j int) bool { return durations[i] < durations[j] })
			t.Logf("p95=%v peak=%v throughput=%.1f/s", durations[45], durations[samples-1], throughput)
			rows, err := db.Query(`SELECT query,calls,total_exec_time,rows FROM public.pg_stat_statements
				WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
				ORDER BY total_exec_time DESC`)
			if err != nil {
				t.Fatal(err)
			}
			defer rows.Close()
			for rows.Next() {
				var query string
				var calls, count int
				var ms float64
				if err := rows.Scan(&query, &calls, &ms, &count); err != nil {
					t.Fatal(err)
				}
				t.Logf("%6.2f ms/request %5.1f rows/request %5.2f calls/request %.110s", ms/samples,
					float64(count)/samples, float64(calls)/samples, strings.Join(strings.Fields(query), " "))
			}
			if err := rows.Err(); err != nil {
				t.Fatal(err)
			}
		})
	}
}
