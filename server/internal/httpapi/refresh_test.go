package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
	"github.com/caltseng/phalanx/server/internal/testdb"
)

// Hang guards for passes whose units should all succeed. Commits on loaded Windows
// runners take seconds, so a tight budget would test the disk, not the pass.
const (
	healthyPassTimeout = 5 * time.Minute
	healthyUnitTimeout = 30 * time.Second
)

func TestMaintenancePassDrainsPagesUnderReportLoad(t *testing.T) {
	app, path := fixtureAppDatabase(t)
	started := time.Now()
	now := time.Unix(2_000_000_000, 0)
	app.Clock = func() time.Time { return now }
	upstream, upstreamExecution := pendingReport(t, app, path, application.ReportStorage, "# Prerequisite")
	db := testdb.Open(t, path)
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := db.Exec(query, args...); err != nil {
			t.Fatal(err)
		}
	}
	exec("DELETE FROM report_finalizations WHERE execution_id=?", upstreamExecution)
	body := contract.Intake{
		RepositoryID: "fixture", Target: "report", Priority: "normal", PublicationMode: "ready",
		ContextLinks: []string{}, AcceptanceCriteria: []string{},
		Dependencies: []contract.Prerequisite{{UpstreamID: upstream, Milestone: "report"}},
	}
	for i := range 66 {
		body.Goal = fmt.Sprintf("Dependent %d", i)
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		_, err := app.Intake(ctx, body, nil)
		cancel()
		if err != nil {
			t.Fatal(err)
		}
	}
	var ids []string
	rows, err := db.Query("SELECT item_id FROM work_dependencies WHERE upstream_id=? ORDER BY item_id", upstream)
	if err != nil {
		t.Fatal(err)
	}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			t.Fatal(err)
		}
		ids = append(ids, id)
	}
	if err := rows.Close(); err != nil {
		t.Fatal(err)
	}
	if err := rows.Err(); err != nil || len(ids) != 66 {
		t.Fatal(len(ids), err)
	}
	exec("INSERT INTO dependency_refresh_jobs VALUES (?, '', 0)", upstream)
	exec("INSERT INTO dependency_audit(id,cursor) VALUES (1,'')")
	readCursor := func(query string, args ...any) *string {
		t.Helper()
		var value *string
		if err := db.QueryRow(query, args...).Scan(&value); err != nil {
			t.Fatal(err)
		}
		return value
	}
	count := func(query string, want int) {
		t.Helper()
		var got int
		if err := db.QueryRow(query).Scan(&got); err != nil || got != want {
			t.Fatalf("%s: got %d, want %d (%v)", query, got, want, err)
		}
	}
	pass := func(want *time.Time) {
		t.Helper()
		passCtx, cancel := context.WithTimeout(context.Background(), healthyPassTimeout)
		defer cancel()
		passStarted := time.Now()
		next, err := app.RunMaintenancePass(passCtx, time.Second, healthyUnitTimeout)
		if err != nil || (next == nil) != (want == nil) || (want != nil && !want.Equal(*next)) {
			t.Fatalf("after %s: next wake %v, want %v: %v", time.Since(passStarted), next, want, err)
		}
	}
	for i := range 65 {
		pendingReport(t, app, path, application.ReportStorage, fmt.Sprintf("# Report %d", i))
	}
	_, future := pendingReport(t, app, path, application.ReportStorage, "# Future retry")
	_, stalled := pendingReport(t, app, path, application.ReportStorage, "# Stalled report")
	futureWake := now.Add(time.Minute)
	exec("UPDATE report_finalizations SET due_at=? WHERE execution_id=?", futureWake.Unix(), future)
	exec("UPDATE report_finalizations SET due_at=NULL WHERE execution_id=?", stalled)
	t.Logf("prepared maintenance workload in %s", time.Since(started))
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	next, err := app.RunMaintenancePass(ctx, time.Minute, time.Second)
	cancel()
	if next != nil || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("an exhausted work window should admit no units", next, err)
	}
	count("SELECT count(*) FROM reports", 0)
	for page, want := range []int{32, 64} {
		pass(&now)
		count("SELECT count(*) FROM reports", want+page)
		cursor := ids[want-1]
		if got := readCursor("SELECT cursor FROM dependency_refresh_jobs WHERE upstream_id=?", upstream); got == nil || *got != cursor {
			t.Fatalf("upstream page %d: want %s, got %v", page, cursor, got)
		}
		if got := readCursor("SELECT cursor FROM dependency_audit WHERE id=1"); got == nil || *got != cursor {
			t.Fatalf("audit page %d: want %s, got %v", page, cursor, got)
		}
		if page == 0 {
			now = now.Add(time.Second)
			exec("INSERT INTO report_finalizations(execution_id,intent_version,due_at) VALUES (?,2,0)", upstreamExecution)
			ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
			_, err := app.FinalizeAttempt(ctx, upstreamExecution)
			cancel()
			if err != nil {
				t.Fatal(err)
			}
			var scheduled int64
			if err := db.QueryRow("SELECT scheduled_at FROM dependency_refresh_jobs WHERE upstream_id=?", upstream).Scan(&scheduled); err != nil ||
				scheduled != now.UnixNano() {
				t.Fatal("new upstream evidence did not replace the pending continuation", scheduled, err)
			}
			count("SELECT count(*) FROM executions WHERE item_id IN (SELECT item_id FROM work_dependencies) AND dependency_wait_json IS NULL", 32)
		}
	}
	pass(&futureWake)
	count("SELECT count(*) FROM dependency_refresh_jobs", 0)
	count("SELECT count(*) FROM executions WHERE item_id IN (SELECT item_id FROM work_dependencies) AND dependency_wait_json IS NULL", 66)
	if got := readCursor("SELECT cursor FROM dependency_audit WHERE id=1"); got != nil {
		t.Fatalf("audit did not clear: %s", *got)
	}
	pass(&futureWake)
	count("SELECT count(*) FROM reports", 66)
	now = futureWake
	pass(nil)
	pass(nil)
	count("SELECT count(*) FROM reports", 67)
	count("SELECT count(*) FROM transition_history WHERE version=3", 67)
}

type uncertainMaintenanceWrite struct {
	storage.Store
	commit bool
	writes int
}

func (s *uncertainMaintenanceWrite) Write(ctx context.Context, fn func(storage.Tx) error) error {
	s.writes++
	if s.commit {
		if err := s.Store.Write(ctx, fn); err != nil {
			return err
		}
	}
	return &storage.UnknownCommit{Cause: context.DeadlineExceeded, Backend: "SQLite"}
}

func TestMaintenancePassReconcilesUnknownReportCommit(t *testing.T) {
	for _, tc := range []struct {
		name   string
		commit bool
	}{
		{"committed", true},
		{"still due", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			app, path := fixtureAppDatabase(t)
			_, id := pendingReport(t, app, path, application.ReportStorage, "# Pending")
			store := &uncertainMaintenanceWrite{Store: app.Store, commit: tc.commit}
			app.Store = store
			ctx, cancel := context.WithTimeout(context.Background(), healthyPassTimeout)
			defer cancel()
			next, err := app.RunMaintenancePass(ctx, time.Second, healthyUnitTimeout)
			var unknown *storage.UnknownCommit
			if next != nil || (tc.commit && err != nil) || (!tc.commit && !errors.As(err, &unknown)) {
				t.Fatalf("commit=%t: next wake %v, error %v", tc.commit, next, err)
			}
			if store.writes != 1 {
				t.Fatalf("attempted %d writes, want 1", store.writes)
			}
			var reports int
			if err := testdb.Open(t, path).QueryRow("SELECT count(*) FROM reports WHERE execution_id=?", id).Scan(&reports); err != nil || (reports == 1) != tc.commit {
				t.Fatalf("commit=%t: stored %d reports: %v", tc.commit, reports, err)
			}
		})
	}
}

type slowFirstMaintenanceWrite struct {
	storage.Store
	waited bool
}

func (s *slowFirstMaintenanceWrite) Write(ctx context.Context, fn func(storage.Tx) error) error {
	if !s.waited {
		s.waited = true
		<-ctx.Done()
		return ctx.Err()
	}
	return s.Store.Write(ctx, fn)
}

func TestMaintenancePassMakesProgressAfterUpstreamTimeout(t *testing.T) {
	app, path := fixtureAppDatabase(t)
	pendingReport(t, app, path, application.ReportStorage, "# Independent report")
	upstream, unusedJob := pendingReport(t, app, path, application.ReportStorage, "# Prerequisite")
	db := testdb.Open(t, path)
	if _, err := db.Exec("DELETE FROM report_finalizations WHERE execution_id=?", unusedJob); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO dependency_refresh_jobs VALUES (?, '', 0);
		INSERT INTO dependency_audit(id,cursor) VALUES (1,'')`, upstream); err != nil {
		t.Fatal(err)
	}
	app.Store = &slowFirstMaintenanceWrite{Store: app.Store}
	// The stalled unit waits out its whole budget, and the healthy units share the
	// same limit. Single commits on slow Windows runners have exceeded one second.
	const unitTimeout = 2 * time.Second
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if next, err := app.RunMaintenancePass(ctx, time.Second, unitTimeout); !errors.Is(err, context.DeadlineExceeded) ||
		!strings.Contains(err.Error(), "upstream refresh") || next != nil {
		t.Fatal("failed unit should trigger transport retry", next, err)
	}
	var jobs, reports, audit int
	if err := db.QueryRow(`SELECT
		(SELECT count(*) FROM dependency_refresh_jobs),
		(SELECT count(*) FROM reports),
		(SELECT count(*) FROM dependency_audit WHERE cursor IS NOT NULL)`).
		Scan(&jobs, &reports, &audit); err != nil || jobs != 1 || reports != 1 || audit != 0 {
		t.Fatal("failed job should remain while audit and reports progress", jobs, reports, audit, err)
	}
	retry, retryCancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer retryCancel()
	if next, err := app.RunMaintenancePass(retry, time.Second, unitTimeout); err != nil || next != nil {
		t.Fatal("replay should drain the failed job", next, err)
	}
}

type lateMaintenanceScan struct {
	storage.Store
	reads int
}

func (s *lateMaintenanceScan) Read(ctx context.Context, fn func(storage.Tx) error) error {
	s.reads++
	err := s.Store.Read(ctx, fn)
	if s.reads == 3 && err == nil {
		<-ctx.Done()
	}
	return err
}

func TestMaintenancePassRejectsScanThatReturnsInHandoffWindow(t *testing.T) {
	app, _ := fixtureAppDatabase(t)
	app.Store = &lateMaintenanceScan{Store: app.Store}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if next, err := app.RunMaintenancePass(ctx, 700*time.Millisecond, 25*time.Millisecond); next != nil || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("delayed store cleanup should trigger transport retry", next, err)
	}
}

type cancelAfterMaintenanceWrite struct {
	storage.Store
	cancel context.CancelFunc
	writes int
}

func (s *cancelAfterMaintenanceWrite) Write(ctx context.Context, fn func(storage.Tx) error) error {
	s.writes++
	err := s.Store.Write(ctx, fn)
	s.cancel()
	return err
}

func TestMaintenancePassShutdownResumesCommittedProgress(t *testing.T) {
	app, path := fixtureAppDatabase(t)
	upstream, _ := pendingReport(t, app, path, application.ReportStorage, "# Pending")
	db := testdb.Open(t, path)
	if _, err := db.Exec(`INSERT INTO dependency_refresh_jobs VALUES (?, '', 0);
		INSERT INTO dependency_audit(id,cursor) VALUES (1,'')`, upstream); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), healthyPassTimeout)
	defer cancel()
	store := app.Store
	interrupt := &cancelAfterMaintenanceWrite{Store: store, cancel: cancel}
	app.Store = interrupt
	if next, err := app.RunMaintenancePass(ctx, time.Second, healthyUnitTimeout); err == nil || next != nil || interrupt.writes != 1 {
		t.Fatal("cancellation should stop admission after the first write", next, err, interrupt.writes)
	}
	var jobs, reports, audit int
	if err := db.QueryRow(`SELECT
		(SELECT count(*) FROM dependency_refresh_jobs),
		(SELECT count(*) FROM reports),
		(SELECT count(*) FROM dependency_audit WHERE cursor IS NOT NULL)`).
		Scan(&jobs, &reports, &audit); err != nil || jobs != 0 || reports != 0 || audit != 1 {
		t.Fatal("shutdown lost committed progress or admitted another unit", jobs, reports, audit, err)
	}
	ctx, resumeCancel := context.WithTimeout(context.Background(), healthyPassTimeout)
	defer resumeCancel()
	if next, err := application.New(store).RunMaintenancePass(ctx, time.Second, healthyUnitTimeout); err != nil || next != nil {
		t.Fatal("replay should drain the audit and pending report", next, err)
	}
}

func TestBoundedDependencyRefreshAndRestartAuditCursor(t *testing.T) {
	app, path := fixtureAppDatabase(t)
	body := contract.Intake{
		RepositoryID: "fixture", Goal: "Prerequisite", Target: "report", Priority: "normal",
		PublicationMode: "ready", ContextLinks: []string{}, AcceptanceCriteria: []string{},
		Dependencies: []contract.Prerequisite{},
	}
	readItem := func(value any, err error) (string, string) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		var item struct {
			ID        string            `json:"id"`
			Execution storage.Execution `json:"execution"`
		}
		if err := json.Unmarshal(raw, &item); err != nil {
			t.Fatal(err)
		}
		return item.ID, item.Execution.ID
	}
	upstream, executionID := readItem(app.Intake(context.Background(), body, nil))
	body.Dependencies = []contract.Prerequisite{{UpstreamID: upstream, Milestone: "report"}}
	items := []string{}
	for index := 0; index < 37; index++ {
		body.Goal = fmt.Sprintf("Dependent %d", index)
		itemID, _ := readItem(app.Intake(context.Background(), body, nil))
		items = append(items, itemID)
	}
	sort.Strings(items)
	if _, err := app.RequestStop(context.Background(), upstream, executionID,
		contract.Cancellation{ExpectedVersion: "1", Reason: "Stop prerequisite"}, application.CloseFailure, nil); err != nil {
		t.Fatal(err)
	}
	db := testdb.Open(t, path)
	var cursor string
	if err := db.QueryRow("SELECT cursor FROM dependency_refresh_jobs WHERE upstream_id=?", upstream).Scan(&cursor); err != nil ||
		cursor != items[31] {
		t.Fatal("transition did not fence a bounded 32-item refresh continuation", cursor, err)
	}
	var refreshed int
	if err := db.QueryRow("SELECT count(*) FROM executions WHERE dependency_wait_json LIKE '%Prerequisite status is failed%'").
		Scan(&refreshed); err != nil || refreshed != 32 {
		t.Fatal("transition did not limit immediate dependency fanout to 32", refreshed, err)
	}
	store, err := sqlite.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := store.Close(); err != nil {
			t.Error(err)
		}
	})
	restarted := application.New(store)
	if worked, err := restarted.ProcessRefresh(context.Background()); err != nil || !worked {
		t.Fatal("persisted dependency continuation did not resume", worked, err)
	}
	var jobs int
	if err := db.QueryRow("SELECT count(*) FROM dependency_refresh_jobs").Scan(&jobs); err != nil || jobs != 0 {
		t.Fatal("finished bounded continuation did not clear its job", jobs, err)
	}
	if err := db.QueryRow("SELECT count(*) FROM executions WHERE dependency_wait_json LIKE '%Prerequisite status is failed%'").
		Scan(&refreshed); err != nil || refreshed != 37 {
		t.Fatal("restart lost the remaining dependency fanout", refreshed, err)
	}
	if _, err := db.Exec("INSERT INTO dependency_audit(id,cursor) VALUES (1,?)", items[0]); err != nil {
		t.Fatal(err)
	}
	if err := restarted.StartReconciliation(context.Background()); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT cursor FROM dependency_audit WHERE id=1").Scan(&cursor); err != nil ||
		cursor != items[32] {
		t.Fatal("restart reset an unfinished dependency audit cursor", cursor, err)
	}
	if worked, err := restarted.ProcessRefresh(context.Background()); err != nil || !worked {
		t.Fatal("audit did not resume its remaining batch", worked, err)
	}
	var finalCursor *string
	if err := db.QueryRow("SELECT cursor FROM dependency_audit WHERE id=1").Scan(&finalCursor); err != nil || finalCursor != nil {
		t.Fatal("finished restart audit did not clear its cursor", finalCursor, err)
	}
	var state string
	if err := db.QueryRow("SELECT state_json FROM executions WHERE id=?", executionID).Scan(&state); err != nil ||
		!strings.Contains(state, `"status":"failed"`) {
		t.Fatal("dependency job changed the prerequisite lifecycle", state, err)
	}
}
