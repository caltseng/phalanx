package application

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"testing"

	driverSQLite "modernc.org/sqlite"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/sqlstore"
	"github.com/caltseng/phalanx/server/internal/storage"
)

// statementStore runs writes on a connection that counts the SQL statements of each transaction.
type statementStore struct {
	storage.Store
	db           *sql.DB
	statements   int
	transactions []int
	failAt       int // 1-based write transaction to roll back; zero for none
}

type statementConn struct {
	driver.Conn
	store *statementStore
}

func (c statementConn) ExecContext(ctx context.Context, query string, args []driver.NamedValue) (driver.Result, error) {
	c.store.statements++
	return c.Conn.(driver.ExecerContext).ExecContext(ctx, query, args)
}

func (c statementConn) QueryContext(ctx context.Context, query string, args []driver.NamedValue) (driver.Rows, error) {
	c.store.statements++
	return c.Conn.(driver.QueryerContext).QueryContext(ctx, query, args)
}

func (s *statementStore) Connect(context.Context) (driver.Conn, error) {
	var path string
	if err := s.db.QueryRow("SELECT file FROM pragma_database_list WHERE name='main'").Scan(&path); err != nil {
		return nil, err
	}
	conn, err := s.Driver().Open(path + "?_pragma=busy_timeout(5000)&_pragma=foreign_keys(ON)")
	return statementConn{conn, s}, err
}

func (s *statementStore) Driver() driver.Driver { return &driverSQLite.Driver{} }

func (s *statementStore) Write(ctx context.Context, write func(storage.Tx) error) error {
	counted := sql.OpenDB(s)
	defer counted.Close()
	conn, err := counted.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	s.statements = 0
	err = write(sqlstore.New(ctx, conn, sqlstore.SQLite, func(err error) error { return err }))
	s.transactions = append(s.transactions, s.statements)
	if err == nil && len(s.transactions) == s.failAt {
		err = errors.New("injected transaction failure")
	}
	if err != nil {
		_, rollback := conn.ExecContext(ctx, "ROLLBACK")
		return errors.Join(err, rollback)
	}
	_, err = conn.ExecContext(ctx, "COMMIT")
	return err
}

func scoutRow(t *testing.T, db *sql.DB, query string, args ...any) string {
	t.Helper()
	var value sql.NullString
	if err := db.QueryRow(query, args...).Scan(&value); err != nil {
		t.Fatal(err)
	}
	return value.String
}

func TestFullScoutPageBoundsEachTransactionAndKeepsItsCursor(t *testing.T) {
	// PostgreSQL ends a transaction after six seconds; each statement is a round trip.
	const maxStatements = 400
	app, db := scoutStore(t)
	store := &statementStore{Store: app.Store, db: db}
	app.Store = store
	ctx := context.Background()
	claim := func() *storage.ScoutPass {
		t.Helper()
		raw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: "captain"})
		if err != nil {
			t.Fatal(err)
		}
		return decodeScoutClaim(t, raw)
	}
	page := func(row *storage.ScoutPass) contract.ScoutPage {
		request := nativeScoutPage(row)
		issue := request.Issues[0]
		request.Issues, request.HasMore, request.LastUpdatedAt = nil, true, &issue.UpdatedAt
		for number := 1; number <= 100; number++ {
			issue.Number = json.Number(strconv.Itoa(number))
			issue.Title = fmt.Sprintf("Synthetic scout work %d", number)
			request.Issues = append(request.Issues, issue)
		}
		return request
	}
	items := func() string {
		return scoutRow(t, db, "SELECT count(*) FROM issue_sources WHERE item_id IS NOT NULL")
	}

	// A failure in the third transaction keeps the first two and leaves the cursor and claim alone.
	first := claim()
	request := page(first)
	store.transactions, store.failAt = nil, 3
	if _, err := app.ScoutPage(ctx, first.ID, request); err == nil {
		t.Fatal("transaction failure was hidden")
	}
	if got := items(); got != strconv.Itoa(2*scoutPageBatch) {
		t.Fatal("completed transactions were not kept", got)
	}
	if got := scoutRow(t, db, "SELECT count(*) FROM issue_scout_cursors"); got != "0" {
		t.Fatal("cursor moved before its page was recorded")
	}
	if got := scoutRow(t, db, "SELECT claim_id FROM issue_scout_passes WHERE id=?", first.ID); got != *first.ClaimID {
		t.Fatal("failed page released its claim", got)
	}

	// Sending the page again imports only the rest, then moves the cursor.
	store.failAt = 0
	result, err := app.ScoutPage(ctx, first.ID, request)
	if err != nil {
		t.Fatal(err)
	}
	if got := items(); got != "100" {
		t.Fatal("page was not imported exactly once", got)
	}
	if got := scoutRow(t, db, "SELECT count(*) FROM work_items WHERE id NOT IN ('up','down')"); got != "100" {
		t.Fatal("retry duplicated work", got)
	}
	if got := scoutRow(t, db, "SELECT counts_json FROM issue_scout_passes WHERE id=?", first.ID); got != `{"imported":100}` {
		t.Fatal("retry miscounted the page", got)
	}
	if got := scoutRow(t, db, "SELECT since FROM issue_scout_cursors"); got != timestamp(request.LastUpdatedAt.Time) {
		t.Fatal("cursor did not move to the page's last update", got)
	}
	replayed, err := app.ScoutPage(ctx, first.ID, request)
	if err != nil || string(responseJSON(t, result)) != string(responseJSON(t, replayed)) {
		t.Fatal("finished page did not replay its receipt", err)
	}
	request.HasMore = false
	var conflict *Conflict
	if _, err := app.ScoutPage(ctx, first.ID, request); !errors.As(err, &conflict) {
		t.Fatal("changed page reused a receipt", err)
	}

	// One hundred new issues, the most expensive page.
	for _, table := range []string{"issue_scout_cursors", "issue_sources"} {
		if _, err := db.Exec("DELETE FROM " + table); err != nil {
			t.Fatal(err)
		}
	}
	second := claim()
	request = page(second)
	for index := range request.Issues {
		request.Issues[index].Number = json.Number(strconv.Itoa(1001 + index))
	}
	store.transactions = nil
	if _, err := app.ScoutPage(ctx, second.ID, request); err != nil {
		t.Fatal(err)
	}
	if got := items(); got != "100" {
		t.Fatal("new issues were not imported", got)
	}
	total := 0
	for _, statements := range store.transactions {
		total += statements
		if statements > maxStatements {
			t.Errorf("one transaction ran %d statements, over %d", statements, maxStatements)
		}
	}
	t.Logf("100 new issues: %d statements in transactions of %v", total, store.transactions)
}

// historyStore counts how often a transaction reads the repository's item history.
type historyStore struct {
	storage.Store
	reads []int // one entry per transaction
}

type historyTx struct {
	storage.Tx
	store *historyStore
}

func (tx historyTx) HistoricalIssueItems(repositoryID, repository string) (map[string][]storage.HistoricalIssueItem, error) {
	tx.store.reads[len(tx.store.reads)-1]++
	return tx.Tx.HistoricalIssueItems(repositoryID, repository)
}

func (s *historyStore) counted(perform func(storage.Tx) error) func(storage.Tx) error {
	s.reads = append(s.reads, 0)
	return func(tx storage.Tx) error { return perform(historyTx{tx, s}) }
}

func (s *historyStore) Read(ctx context.Context, read func(storage.Tx) error) error {
	return s.Store.Read(ctx, s.counted(read))
}

func (s *historyStore) Write(ctx context.Context, write func(storage.Tx) error) error {
	return s.Store.Write(ctx, s.counted(write))
}

func TestScoutReadsItemHistoryOncePerTransaction(t *testing.T) {
	app, _ := scoutStore(t)
	ctx := context.Background()
	raw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: "captain"})
	if err != nil {
		t.Fatal(err)
	}
	claim := decodeScoutClaim(t, raw)
	store := &historyStore{Store: app.Store}
	app.Store = store
	candidates := contract.ScoutCandidates{ClaimID: *claim.ClaimID, RepositoryID: "fixture"}
	page := nativeScoutPage(claim)
	issue := page.Issues[0]
	page.Issues = nil
	for number := 1; number <= 100; number++ {
		issue.Number = json.Number(strconv.Itoa(number))
		candidates.Numbers = append(candidates.Numbers, issue.Number)
		page.Issues = append(page.Issues, issue)
	}
	if _, err := app.ScoutCandidates(ctx, claim.ID, candidates); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(store.reads, []int{1}) {
		t.Fatal("candidates read the item history more than once", store.reads)
	}
	store.reads = nil
	if _, err := app.ScoutPage(ctx, claim.ID, page); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(store.reads, []int{1, 1, 1, 1, 1}) {
		t.Fatal("a page transaction read the item history more than once", store.reads)
	}
}
