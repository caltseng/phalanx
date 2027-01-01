package application

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func scoutStore(t *testing.T) (*App, *sql.DB) {
	t.Helper()
	app, db := writerStore(t, 2, 1)
	if _, err := db.Exec(`INSERT INTO issue_scout_settings(id) VALUES (1);
		UPDATE captains SET pickup_json='{"repositories":{"fixture":null}}' WHERE id='captain'`); err != nil {
		t.Fatal(err)
	}
	if _, err := app.ConfigureScout(context.Background(), contract.ScoutSettings{ExpectedRevision: "0",
		Enabled: true, CadenceMinutes: 60, AuthorLogin: "synthetic-author", AuthorID: "9001",
		Repositories: []string{"fixture"}}); err != nil {
		t.Fatal(err)
	}
	return app, db
}

func decodeScoutClaim(t *testing.T, raw any) *storage.ScoutPass {
	t.Helper()
	var response struct {
		Claim *storage.ScoutPass `json:"claim"`
	}
	if err := json.Unmarshal(responseJSON(t, raw), &response); err != nil {
		t.Fatal(err)
	}
	return response.Claim
}

func nativeScoutPage(row *storage.ScoutPass) contract.ScoutPage {
	author, authorID := "synthetic-author", json.Number("9001")
	return contract.ScoutPage{ClaimID: *row.ClaimID, RepositoryID: "fixture", Page: json.Number("1"),
		VerifiedLogin: author, VerifiedID: authorID, Issues: []contract.ScoutIssue{
			{Number: "1", AuthorLogin: &author, AuthorID: &authorID, State: "open",
				Title: "Synthetic scout work", Body: "Synthetic source snow \u96ea",
				UpdatedAt: contract.Timestamp{Time: time.Now().UTC()}},
		}}
}

func TestScoutIntakeSourceCursorAndReceiptsRollbackThenRaceTogether(t *testing.T) {
	app, db := scoutStore(t)
	ctx := context.Background()
	raw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: "captain"})
	if err != nil {
		t.Fatal(err)
	}
	claim := decodeScoutClaim(t, raw)
	if claim == nil {
		t.Fatal("no actual scout allocation", string(responseJSON(t, raw)))
	}
	request := nativeScoutPage(claim)
	var baselineItems int
	if err := db.QueryRow("SELECT count(*) FROM work_items").Scan(&baselineItems); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`CREATE TRIGGER abort_scout_cursor BEFORE UPDATE OF repository_index ON issue_scout_passes
		BEGIN SELECT RAISE(ABORT,'injected cursor failure'); END`); err != nil {
		t.Fatal(err)
	}
	if _, err := app.ScoutPage(ctx, claim.ID, request); err == nil {
		t.Fatal("cursor failure was hidden")
	}
	var items, sources, receipts int
	var currentClaim *string
	if err := db.QueryRow("SELECT count(*) FROM work_items").Scan(&items); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT count(*) FROM issue_sources").Scan(&sources); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT count(*) FROM request_receipts").Scan(&receipts); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT claim_id FROM issue_scout_passes WHERE id=?", claim.ID).Scan(&currentClaim); err != nil {
		t.Fatal(err)
	}
	if items != baselineItems || sources != 0 || receipts != 0 || !sameText(currentClaim, claim.ClaimID) {
		t.Fatal("scout page fault retained partial intake/source/receipt/cursor effects", items, sources, receipts, currentClaim)
	}
	if _, err := db.Exec("DROP TRIGGER abort_scout_cursor"); err != nil {
		t.Fatal(err)
	}
	results := make([]any, 2)
	failures := make([]error, 2)
	var writers sync.WaitGroup
	for index := range 2 {
		writers.Add(1)
		go func(index int) {
			defer writers.Done()
			results[index], failures[index] = app.ScoutPage(ctx, claim.ID, request)
		}(index)
	}
	writers.Wait()
	for _, err := range failures {
		if err != nil {
			t.Fatal(err)
		}
	}
	if string(responseJSON(t, results[0])) != string(responseJSON(t, results[1])) {
		t.Fatal("page receipt replay replaced its captured response", string(responseJSON(t, results[0])), string(responseJSON(t, results[1])))
	}
	if err := db.QueryRow("SELECT count(*) FROM work_items").Scan(&items); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT count(*) FROM issue_sources").Scan(&sources); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT count(*) FROM request_receipts").Scan(&receipts); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT claim_id FROM issue_scout_passes WHERE id=?", claim.ID).Scan(&currentClaim); err != nil {
		t.Fatal(err)
	}
	if items != baselineItems+1 || sources != 1 || receipts != 2 || currentClaim != nil {
		t.Fatal("racing replay duplicated intake or failed to release the page claim", items, sources, receipts, currentClaim)
	}
}

func TestScoutSingleClaimHandoffAndSettingsSupersedeFenceOldPages(t *testing.T) {
	app, db := scoutStore(t)
	ctx := context.Background()
	now := timestamp(time.Now().UTC())
	if _, err := db.Exec(`INSERT INTO captains(id,session_ref,charter_revision,pickup_json,state,created_at,heartbeat_at)
		VALUES ('successor','synthetic-successor','charter','{"repositories":{"fixture":null}}','active',?,?)`, now, now); err != nil {
		t.Fatal(err)
	}
	captains := []string{"captain", "successor"}
	responses := make([]any, 2)
	failures := make([]error, 2)
	var workers sync.WaitGroup
	for index, captain := range captains {
		workers.Add(1)
		go func(index int, captain string) {
			defer workers.Done()
			responses[index], failures[index] = app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: captain})
		}(index, captain)
	}
	workers.Wait()
	var claim *storage.ScoutPass
	count := 0
	for index, err := range failures {
		if err != nil {
			t.Fatal(err)
		}
		if current := decodeScoutClaim(t, responses[index]); current != nil {
			claim, count = current, count+1
		}
	}
	if count != 1 {
		t.Fatal("racing Captains created competing page claims", responses)
	}
	oldPage := nativeScoutPage(claim)
	owner, successor := *claim.CaptainID, "captain"
	if owner == successor {
		successor = "successor"
	}
	if _, err := db.Exec("UPDATE captains SET state='ending' WHERE id=?", owner); err != nil {
		t.Fatal(err)
	}
	if _, err := app.ScoutPage(ctx, claim.ID, oldPage); err == nil {
		t.Fatal("ending Captain completed its old page")
	}
	newRaw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: successor})
	if err != nil {
		t.Fatal(err)
	}
	current := decodeScoutClaim(t, newRaw)
	if current == nil || current.ID != claim.ID || sameText(current.ClaimID, claim.ClaimID) || *current.CaptainID != successor {
		t.Fatal("successor did not reclaim the same durable cursor", string(responseJSON(t, newRaw)))
	}
	var conflict *Conflict
	if _, err := app.ScoutPage(ctx, claim.ID, oldPage); !errors.As(err, &conflict) {
		t.Fatal("superseded claim was not fenced", err)
	}
	if _, err := app.ConfigureScout(ctx, contract.ScoutSettings{ExpectedRevision: "1", Enabled: false,
		CadenceMinutes: 60, AuthorLogin: "synthetic-author", AuthorID: "9001", Repositories: []string{"fixture"}}); err != nil {
		t.Fatal(err)
	}

	if _, err := app.ScoutPage(ctx, current.ID, nativeScoutPage(current)); !errors.As(err, &conflict) {
		t.Fatal("settings supersession did not fence the prior pass", err)
	}
	var sourceCount int
	if err := db.QueryRow("SELECT count(*) FROM issue_sources").Scan(&sourceCount); err != nil || sourceCount != 0 {
		t.Fatal("refused old pages changed source or intake state", sourceCount, err)
	}
}

func TestScoutClaimExpiresAcrossAppReplacement(t *testing.T) {
	app, _ := scoutStore(t)
	ctx := context.Background()
	start := app.Clock().UTC().Truncate(time.Microsecond).Add(time.Second)
	now := start
	app.Clock = func() time.Time { return now }
	request := contract.ScoutClaim{CaptainID: "captain"}
	claim := func(replica *App) *storage.ScoutPass {
		t.Helper()
		result, err := replica.ClaimScout(ctx, request)
		if err != nil {
			t.Fatal(err)
		}
		return decodeScoutClaim(t, result)
	}
	original := claim(app)
	if original == nil || original.ClaimID == nil {
		t.Fatal("expected an initial scout claim")
	}
	cold := New(app.Store)
	cold.Clock = app.Clock
	now = start.Add(10*time.Minute - time.Microsecond)
	if got := claim(cold); got != nil {
		t.Fatal("cold app reclaimed a live scout page", got)
	}
	now = start.Add(10 * time.Minute)
	recovered := claim(cold)
	if recovered == nil || recovered.ID != original.ID || recovered.ClaimID == nil ||
		sameText(recovered.ClaimID, original.ClaimID) {
		t.Fatal("expiry did not restore the same scout pass with a fresh claim", recovered)
	}
	var conflict *Conflict
	if _, err := cold.ScoutPage(ctx, original.ID, nativeScoutPage(original)); !errors.As(err, &conflict) {
		t.Fatal("expired scout claim was not fenced", err)
	}
}

func TestScoutCadenceOnlyChangesPreserveActivePassAndScheduleSavedCadence(t *testing.T) {
	app, db := scoutStore(t)
	ctx := context.Background()
	now := time.Now().UTC().Add(time.Minute)
	app.Clock = func() time.Time { return now }
	raw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: "captain"})
	if err != nil {
		t.Fatal(err)
	}
	claim := decodeScoutClaim(t, raw)
	if claim == nil {
		t.Fatal("no scout claim")
	}
	var dueBefore string
	if err := db.QueryRow("SELECT due_at FROM issue_scout_settings").Scan(&dueBefore); err != nil {
		t.Fatal(err)
	}
	request := contract.ScoutSettings{Enabled: true, AuthorLogin: "synthetic-author", AuthorID: "9001",
		Repositories: []string{"fixture"}}
	for index, cadence := range []int64{15, 30, 60, 180, 360, 720, 1440} {
		request.ExpectedRevision = json.Number(fmt.Sprint(index + 1))
		request.CadenceMinutes = cadence
		if _, err := app.ConfigureScout(ctx, request); err != nil {
			t.Fatal(err)
		}
		var current *storage.ScoutPass
		if err := app.Store.Read(ctx, func(tx storage.Tx) error {
			current, err = tx.ScoutPass(claim.ID)
			return err
		}); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(current, claim) {
			t.Fatal("cadence save changed active claim/cursor/retry", current, claim)
		}
		var due string
		if err := db.QueryRow("SELECT due_at FROM issue_scout_settings").Scan(&due); err != nil || due != dueBefore {
			t.Fatal("cadence save changed current due time", due, err)
		}
	}
	if _, err := app.ScoutPage(ctx, claim.ID, nativeScoutPage(claim)); err != nil {
		t.Fatal("saved cadence fenced active page", err)
	}
	var nextDue string
	if err := db.QueryRow("SELECT due_at FROM issue_scout_settings").Scan(&nextDue); err != nil {
		t.Fatal(err)
	}
	if nextDue != timestamp(now.Add(1440*time.Minute)) {
		t.Fatal("scheduler did not use saved cadence", nextDue)
	}
}

func TestScoutStatusKeepsLastCompletionAndMarksAnUnfinishedPassOverdue(t *testing.T) {
	app, db := scoutStore(t)
	ctx := context.Background()
	now := time.Now().UTC().Truncate(time.Microsecond).Add(time.Minute)
	app.Clock = func() time.Time { return now }
	checkStatus := func(wantCompletedAt *string, wantOverdue bool) {
		t.Helper()
		raw, err := app.ScoutStatus(ctx)
		if err != nil {
			t.Fatal(err)
		}
		var got struct {
			LastCompletedAt *string `json:"last_completed_at"`
			Overdue         *bool   `json:"overdue"`
		}
		if err := json.Unmarshal(responseJSON(t, raw), &got); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(got.LastCompletedAt, wantCompletedAt) || got.Overdue == nil || *got.Overdue != wantOverdue {
			t.Fatalf("unexpected scout status: %s", responseJSON(t, raw))
		}
	}
	claim := func() *storage.ScoutPass {
		t.Helper()
		raw, err := app.ClaimScout(ctx, contract.ScoutClaim{CaptainID: "captain"})
		if err != nil {
			t.Fatal(err)
		}
		row := decodeScoutClaim(t, raw)
		if row == nil {
			t.Fatal("no scout claim")
		}
		return row
	}

	checkStatus(nil, false)
	first := claim()
	if _, err := app.ScoutPage(ctx, first.ID, nativeScoutPage(first)); err != nil {
		t.Fatal(err)
	}
	lastCompletedAt := timestamp(now)
	now = now.Add(time.Hour)
	if _, err := db.Exec("UPDATE captains SET heartbeat_at=? WHERE id='captain'", timestamp(now)); err != nil {
		t.Fatal(err)
	}
	second := claim()
	page := nativeScoutPage(second)
	page.HasMore, page.LastUpdatedAt = true, &page.Issues[0].UpdatedAt
	if _, err := app.ScoutPage(ctx, second.ID, page); err != nil {
		t.Fatal(err)
	}
	now = now.Add(time.Hour - time.Microsecond)
	checkStatus(&lastCompletedAt, false)
	now = now.Add(time.Microsecond)
	checkStatus(&lastCompletedAt, true)

	if _, err := app.ConfigureScout(ctx, contract.ScoutSettings{ExpectedRevision: "1", Enabled: false,
		CadenceMinutes: 60, AuthorLogin: "synthetic-author", AuthorID: "9001", Repositories: []string{"fixture"}}); err != nil {
		t.Fatal(err)
	}
	checkStatus(&lastCompletedAt, false)
}
