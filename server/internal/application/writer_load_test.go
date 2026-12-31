package application

import (
	"encoding/json"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
)

func BenchmarkWriterObservationPass(b *testing.B) {
	const writers, history = 16, 1024
	app, db := writerStore(b, writers+int64(b.N)+1, int64(b.N)+1)
	now := time.Now().UTC()
	app.Clock = func() time.Time { return now }
	ctx := b.Context()
	stamp := timestamp(now)
	seed, err := db.Begin()
	if err != nil {
		b.Fatal(err)
	}
	defer seed.Rollback()
	exec := func(query string, args ...any) {
		b.Helper()
		if _, err := seed.Exec(query, args...); err != nil {
			b.Fatal(err)
		}
	}
	type job struct{ item, execution, writer string }
	newJob := func(i int, state State) job {
		j := job{fmt.Sprintf("synthetic-%d", i), fmt.Sprintf("execution-%d", i), fmt.Sprintf("writer-%d", i)}
		raw, err := contract.Canonical(state)
		if err != nil {
			b.Fatal(err)
		}
		exec("INSERT INTO work_items VALUES (?,'fixture','{}',?)", j.item, stamp)
		exec(`INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at,queue_repository,queue_priority,ready_since)
			VALUES (?,?,1,?,?,?,'fixture',1,?)`, j.execution, j.item, raw, stamp, stamp, now.Add(-time.Second).UnixMilli())
		return j
	}
	const base = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	head := func(i int) string { return fmt.Sprintf("%040x", i) }
	var jobs []job
	for i := range writers {
		state := Start(MergedTarget, ReadyMode)
		state.Stage, state.Status = Delivery, WaitingForExternal
		state.Wait = &Wait{"Await current PR", "observation"}
		state.PrimaryPR = pointer(fmt.Sprintf("https://github.com/example/fixture/pull/%d", i+1))
		state.Candidate = pointer(head(1))
		j := newJob(i, state)
		jobs = append(jobs, j)
		exec(`INSERT INTO writers (id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,confirmed_at,building)
			VALUES (?,?,?,'captain','synthetic-runtime',?,?,'busy',?,?,0)`, j.writer, j.execution, j.item, j.writer, j.writer, stamp, stamp)
		for h := range history {
			old := timestamp(now.Add(time.Duration(h-history) * time.Second))
			exec(`INSERT INTO github_observations VALUES (?,?,?,?,1,?,?,?)`, j.execution, *state.PrimaryPR, head(h+1),
				head(h+1), old, old, `{"pr":null}`)
		}
	}
	pickups := make([]job, b.N)
	for i := range pickups {
		pickups[i] = newJob(writers+i, Start(MergedTarget, ReadyMode))
	}
	if err := seed.Commit(); err != nil {
		b.Fatal(err)
	}
	pickup, result := make([]time.Duration, b.N), make([]time.Duration, b.N)
	b.ResetTimer()
	for i, next := range pickups {
		var wg sync.WaitGroup
		start := make(chan struct{})
		wg.Add(writers + 1)
		for n, j := range jobs {
			go func() {
				defer wg.Done()
				<-start
				if _, err := app.CurrentWriter(ctx, j.writer); err != nil {
					b.Error(err)
					return
				}
				revision := head(1)
				if n%2 != 0 {
					revision = head(history + 1 + i)
				}
				observed := contract.Observation{ObservedAt: contract.Timestamp{Time: now.Add(time.Duration(i) * time.Millisecond)},
					PR: &contract.ObservedPull{Number: json.Number(fmt.Sprint(n + 1)), State: "open", HeadRef: itemBranch(j.item),
						HeadSHA: revision, BaseRef: "main", BaseSHA: base, Mergeable: pointer(true)},
					Checks: pointer("pending"), TargetBase: pointer("main"), CheckReasons: []string{}, Feedback: []string{}}
				if _, err := app.RecordObservation(ctx, j.item, j.execution, observed); err != nil {
					b.Error(err)
				}
			}()
		}
		go func() {
			defer wg.Done()
			<-start
			begin := time.Now()
			binding, err := app.RegisterWriter(ctx, next.item, next.execution, contract.WriterRegistration{
				ExpectedVersion: "1", CaptainID: "captain", Runtime: "synthetic-runtime", Nonce: next.writer,
				TokenDigest: contract.Digest(next.writer)})
			pickup[i] = time.Since(begin)
			if err != nil {
				b.Error(err)
				return
			}
			grant := binding.(writerBinding)
			begin = time.Now()
			_, err = app.WriterResult(ctx, next.item, next.execution, grant.Writer.ID, contract.WriterResult{
				ExpectedVersion: "2", AttemptID: grant.Writer.AttemptID, Stage: "development",
				Outcome: "succeeded", Candidate: pointer(head(1))}, nil)
			result[i] = time.Since(begin)
			if err != nil {
				b.Error(err)
			}
		}()
		close(start)
		wg.Wait()
	}
	b.StopTimer()
	for name, samples := range map[string][]time.Duration{"pickup": pickup, "result": result} {
		slices.Sort(samples)
		b.ReportMetric(float64(samples[(len(samples)*95+99)/100-1].Microseconds()), name+"-p95-us")
	}
	b.ReportMetric(float64(writers*2*b.N)/b.Elapsed().Seconds(), "status+observations/s")
}
