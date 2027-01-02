package application

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type countedTitleCatalog struct {
	storage.Tx
	calls int
}

func (tx *countedTitleCatalog) OperatorItemTitles(ids []string) ([]storage.OperatorItemTitle, error) {
	tx.calls++
	return tx.Tx.OperatorItemTitles(ids)
}

func TestOperatorCancellationTitlesUseOneBatchPerPage(t *testing.T) {
	store, db := dependencyStore(t)
	if _, err := db.Exec(`UPDATE work_items SET request_json='{"goal":"# Fallback goal. More details."}' WHERE id='up';
		INSERT INTO item_titles VALUES ('up',1,'Cleared title','owner','stamp'),('up',2,NULL,'owner','stamp'),
			('down',1,'Prior title','owner','stamp'),('down',2,'Current title','owner','stamp')`); err != nil {
		t.Fatal(err)
	}
	details := `{"reason":"Replanned","reason_category":"superseded","superseded_by":["down","up","down"]}`
	rows := make([]storage.OperatorRow, 100)
	for i := range rows {
		rows[i] = storage.OperatorRow{ID: fmt.Sprint(i), ItemID: fmt.Sprintf("item-%d", i), CancellationJSON: &details}
	}
	if err := store.Read(t.Context(), func(tx storage.Tx) error {
		counted := &countedTitleCatalog{Tx: tx}
		for _, size := range []int{1, len(rows)} {
			counted.calls = 0
			cancellations, err := operatorCancellations(counted, rows[:size])
			if err != nil {
				t.Fatal(err)
			}
			if counted.calls != 1 || len(cancellations) != size {
				t.Fatalf("%d rows: %d title batches, %d summaries", size, counted.calls, len(cancellations))
			}
			want := []operatorReplacement{{"down", "Current title"}, {"up", "Fallback goal."}}
			for _, cancel := range cancellations {
				if !slices.Equal(cancel.SupersededBy, want) {
					t.Fatalf("replacements = %v, want %v", cancel.SupersededBy, want)
				}
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestBackfillLegacyCancellationMetadata(t *testing.T) {
	app, db := writerStore(t, 1, 1)
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
		INSERT INTO dependency_audit VALUES (1,NULL)`); err != nil {
		t.Fatal(err)
	}
	const first = "a0000000000000000000000000000001"
	const second = "b0000000000000000000000000000001"
	const ambiguous = "b0000000000000000000000000000002"
	const dependency = "c0000000000000000000000000000001"
	for _, id := range []string{first, second, ambiguous, dependency} {
		if _, err := db.Exec(`INSERT INTO work_items VALUES (?,'fixture','{"goal":"Replacement"}','stamp')`, id); err != nil {
			t.Fatal(err)
		}
	}
	stamp := timestamp(time.Now())
	const group = "plan v2 restructuring"
	const restructure = "Superseded before launch by " + group + " (chat 1234abcd): replaced by "
	const suffix = ". All acceptance criteria carried forward."
	tests := []struct {
		name, reason, category, group string
		ids                           []string
	}{
		{"explicit", "Superseded by item " + first + ". See also " + dependency + ".", "superseded", "", []string{first}},
		{"duplicate", "Verified never-launched duplicate of owner-admitted" + first + ", kept.", "duplicate", "", []string{first}},
		{"narrower duplicate", "Verified never-launched narrower duplicate absorbed by owner-admitted final adoption " + first + "; kept.", "duplicate", "", []string{first}},
		{"restructure", restructure + "overview (" + first[:8] + "), detail " + second[:8] + ", now after " + dependency[:8] + suffix, "superseded", group, []string{first}},
		{"redacted target", restructure + "overview (" + first[:8] + "), Authorization: Bearer\u00a0" + dependency[:8] + suffix, "superseded", group, []string{first}},
		{"reason only", "Re-filed with an added dependency on " + first + ".", "", "", nil},
	}
	for i, test := range tests {
		id := fmt.Sprintf("legacy-%d", i)
		if _, err := db.Exec(`INSERT INTO work_items VALUES (?,'fixture','{"goal":"Cancelled work"}',?)`, id, stamp); err != nil {
			t.Fatal(err)
		}
		if _, err := db.Exec(`INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at,queue_repository,queue_priority)
			SELECT ?,?,1,state_json,?,?,'fixture',1 FROM executions WHERE id='execution'`, id, id, stamp, stamp); err != nil {
			t.Fatal(err)
		}
		request := contract.Cancellation{ExpectedVersion: "1", Reason: test.reason}
		if _, err := app.RequestStop(t.Context(), id, id, request, Cancel, nil); err != nil {
			t.Fatal(err)
		}
	}
	if err := app.StartReconciliation(t.Context()); err != nil {
		t.Fatal(err)
	}
	for i, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			id := fmt.Sprintf("legacy-%d", i)
			var stored string
			if err := db.QueryRow("SELECT details_json FROM transition_history WHERE execution_id=? AND event='cancel'", id).Scan(&stored); err != nil {
				t.Fatal(err)
			}
			var details cancellationDetails
			if err := json.Unmarshal([]byte(stored), &details); err != nil {
				t.Fatal(err)
			}
			if details.Reason != test.reason || details.Category != test.category || details.GroupReason != test.group ||
				!slices.Equal(details.SupersededBy, test.ids) {
				t.Fatalf("stored cancellation = %+v", details)
			}
			response, err := app.OperatorItem(t.Context(), id, ConditionalRead{})
			if err != nil {
				t.Fatal(err)
			}
			item := response.Body.(map[string]any)["item"].(OperatorSummary)
			if item.Cancellation.Category != test.category || item.Cancellation.GroupReason != test.group ||
				len(item.Cancellation.SupersededBy) != len(test.ids) ||
				test.name == "redacted target" && strings.Contains(item.Cancellation.Reason, dependency[:8]) {
				t.Fatalf("rendered cancellation = %+v", item.Cancellation)
			}
		})
	}
	// Reasons written after the upgrade stay unclassified across restarts.
	id := fmt.Sprintf("legacy-%d", len(tests)-1)
	if _, err := db.Exec(`UPDATE transition_history SET details_json=json_set(details_json,'$.reason',?)
		WHERE execution_id=? AND event='cancel'`, tests[0].reason, id); err != nil {
		t.Fatal(err)
	}
	if err := app.StartReconciliation(t.Context()); err != nil {
		t.Fatal(err)
	}
	response, err := app.OperatorItem(t.Context(), id, ConditionalRead{})
	if err != nil {
		t.Fatal(err)
	}
	item := response.Body.(map[string]any)["item"].(OperatorSummary)
	if item.Cancellation.Category != "" || len(item.Cancellation.SupersededBy) != 0 {
		t.Fatal("restart or operator read reinterpreted a reason-only cancellation")
	}
}

func TestReasonTextRedactsBeforeTruncating(t *testing.T) {
	for _, test := range []struct {
		name, input, want string
		limit             int
	}{
		{"token", "push ghp_private github_pat_private failed", "push [redacted] [redacted] failed", 200},
		{"bearer", "Authorization: BeArEr private", "Authorization: [redacted]", 200},
		{"basic", "Basic private", "[redacted]", 200},
		{"assignments", `runner_token="two words" PASSWORD='private' api-key=private lease: private`, "[redacted] [redacted] [redacted] [redacted]", 200},
		{"quoted key", `{"secret_key": "private"}`, `{"[redacted]}`, 200},
		{"overlap", `token="ghp_private other"`, "[redacted]", 200},
		{"word boundaries", "xghp_private αBearer private _token=private", "xghp_private αBearer private _token=private", 200},
		{"unicode prefix", "雪: Bearer private", "雪: [redacted]", 200},
		{"normalization", " \tBearer\u00a0private\nfailed ", "[redacted] failed", 200},
		{"truncate", "雪 ghp_private failed", "雪 [redact…", 10},
		{"ordinary", "Push rejected: permission denied", "Push rejected: permission denied", 200},
	} {
		t.Run(test.name, func(t *testing.T) {
			if got := reasonText(test.input, test.limit); got != test.want {
				t.Fatalf("reasonText = %q, want %q", got, test.want)
			}
		})
	}
}

func TestStoredStateDefaultsAndReadOnlyNullMode(t *testing.T) {
	for _, test := range []struct {
		name, fields string
		status       Status
		mode         PublicationMode
		nullMode     bool
		invalid      bool
	}{
		{name: "omitted", status: Queued, mode: ReadyMode},
		{name: "explicit", fields: `,"status":"running","publication_mode":"draft"`, status: Running, mode: DraftMode},
		{name: "null mode", fields: `,"publication_mode":null`, status: Queued, mode: ReadyMode, nullMode: true},
		{name: "last null mode", fields: `,"publication_mode":"draft","publication_mode":null`, status: Queued, mode: ReadyMode, nullMode: true},
		{name: "null then explicit", fields: `,"status":null,"status":"running","publication_mode":null,"publication_mode":"draft"`, status: Running, mode: DraftMode},
		{name: "null status", fields: `,"status":null`, invalid: true},
		{name: "invalid mode", fields: `,"publication_mode":"invalid"`, invalid: true},
		{name: "invalid wait", fields: `,"wait":{"reason":"","trigger":"resume"}`, invalid: true},
		{name: "invalid intent", fields: `,"stopping":"invalid"`, invalid: true},
		{name: "terminal without output", fields: `,"status":"completed"`, invalid: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			data := json.RawMessage(`{"target":"checked_in","stage":"development"` + test.fields + `}`)
			state, mode, err := decodeStoredState(data, true)
			if (err != nil) != test.invalid {
				t.Fatalf("read-only state error = %v", err)
			}
			if !test.invalid && (state.Status != test.status || state.PublicationMode != test.mode ||
				(mode == nil) != test.nullMode || mode != nil && *mode != test.mode) {
				t.Fatalf("state=%+v mode=%v", state, mode)
			}
			_, err = readState(data)
			if (err != nil) != (test.invalid || test.nullMode) {
				t.Fatalf("authoritative state error = %v", err)
			}
		})
	}
}

func TestOperatorWaitReusesDecodedState(t *testing.T) {
	state := Start(MergedTarget, ReadyMode)
	stopping := Cancelled
	state.Stopping = &stopping
	row := storage.OperatorRow{Status: "queued", StateJSON: "must not decode this again"}
	wait, _, decision, err := operatorWait(row, state, time.Now(), operatorContext{}, nil)
	if err != nil || wait == nil || decision == nil || decision.Code != "closing" {
		t.Fatalf("wait=%+v decision=%+v err=%v", wait, decision, err)
	}
}

func TestOperatorDependencyWaitNamesPrerequisites(t *testing.T) {
	store, db := dependencyStore(t)
	if _, err := db.Exec(`UPDATE work_items SET request_json='{"goal":"Add the host-configurable motion contract. More."}' WHERE id='up';
		INSERT INTO item_titles VALUES ('down',1,'Ship the report','owner','stamp')`); err != nil {
		t.Fatal(err)
	}
	const missing = "725408f472f0484e90cc9af8fd3774d6"
	goal := "Downstream"
	state := `{"target":"checked_in","stage":"development"}`
	wait := func(entries string) storage.OperatorRow {
		return storage.OperatorRow{ID: "e-" + entries, ItemID: "x", Stage: "development", Status: "queued",
			StateJSON: state, Goal: &goal, DependencyWait: &entries, BlockedCount: 1}
	}
	single := wait(`[{"upstream_id":"up","milestone":"checked_in","reason":"Waiting for prerequisite milestone checked_in"}]`)
	multiple := wait(`[{"upstream_id":"up","milestone":"checked_in","reason":"Waiting for prerequisite milestone checked_in"},` +
		`{"upstream_id":"down","milestone":"report","reason":"Prerequisite status is failed. Rerun or replace the prerequisite."}]`)
	absent := wait(`[{"upstream_id":"` + missing + `","reason":"Prerequisite execution is missing. Repair or replace it."}]`)
	if err := store.Read(t.Context(), func(tx storage.Tx) error {
		counted := &countedTitleCatalog{Tx: tx}
		rows := []storage.OperatorRow{single, multiple, absent}
		titles, err := operatorDependencyTitles(counted, rows)
		if err != nil || counted.calls != 1 {
			t.Fatalf("titles=%v calls=%d err=%v", titles, counted.calls, err)
		}
		for _, test := range []struct {
			row  storage.OperatorRow
			want string
		}{
			{single, "Waiting for Add the host-configurable motion contract. to merge"},
			{multiple, "Waiting for Add the host-configurable motion contract. to merge; Ship the report to store its report " +
				"(Prerequisite status is failed. Rerun or replace the prerequisite.)"},
			{absent, "Waiting for an unavailable prerequisite to reach its milestone (Prerequisite execution is missing. Repair or replace it.)"},
		} {
			item, err := operatorSummary(test.row, time.Now(), operatorContext{Titles: titles}, nil)
			if err != nil || item.WaitReason == nil || *item.WaitReason != test.want {
				t.Fatalf("wait reason = %v, want %q (err %v)", item.WaitReason, test.want, err)
			}
			if item.NextStep == nil || item.NextStep.Actor.Kind != "prerequisite" || item.NextAction == nil ||
				*item.NextAction != item.NextStep.Action || strings.Contains(item.NextStep.Summary, missing) {
				t.Fatalf("dependency next step = %+v", item.NextStep)
			}
			if strings.Contains(*item.WaitReason, missing) || item.Pickup == nil || item.Pickup.Code != "dependency" ||
				!strings.HasPrefix(*item.Pickup.Reason, "Waiting on dependency ") {
				t.Fatalf("readable wait changed pickup semantics or exposed a bare id: %+v", item.Pickup)
			}
			if len(item.Dependencies) == 0 || item.Dependencies[0].ItemID != item.BlockedBy[0] {
				t.Fatalf("dependencies do not identify prerequisites: %+v", item.Dependencies)
			}
		}
		// Rows outside pickup (for example with a live writer) also read their prerequisites.
		running := single
		running.Status = "running"
		item, err := operatorSummary(running, time.Now(), operatorContext{Titles: titles}, nil)
		if err != nil || item.WaitReason == nil || *item.WaitReason != "Waiting for Add the host-configurable motion contract. to merge" {
			t.Fatalf("blocked running row reason = %v (err %v)", item.WaitReason, err)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestOperatorSummaryDefersDeploymentValidationToEncoding(t *testing.T) {
	goal, deployment := "Stored deployment", `{"unknown":999999999999999999999999999999,"ratio":1e0}`
	row := storage.OperatorRow{
		StateJSON: `{"target":"checked_in","stage":"development","publication_mode":null}`,
		Stage:     "development", Status: "queued", Goal: &goal, DeploymentJSON: &deployment,
	}
	item, err := operatorSummary(row, time.Now(), operatorContext{}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if item.PublicationMode != nil || string(item.Deployment) != deployment || item.Pickup == nil {
		t.Fatalf("null mode, raw deployment or pickup changed: %+v", item)
	}
	text := string(responseJSON(t, item))
	if !strings.Contains(text, `"unknown":999999999999999999999999999999`) ||
		!strings.Contains(text, `"publication_mode":null`) ||
		strings.Contains(text, `"acceptance_criteria"`) {
		t.Fatal("summary projection changed numeric/null/optional fields", text)
	}
	row.DeploymentJSON = &goal
	item, err = operatorSummary(row, time.Now(), operatorContext{}, nil)
	if err != nil {
		t.Fatal("summary parsed deployment before the response boundary", err)
	}
	if _, err := json.Marshal(item); err == nil {
		t.Fatal("invalid stored deployment did not fail response projection")
	}
}

func TestOperatorMetricsRetainSQLiteKindsAndExactSums(t *testing.T) {
	_, db := writerStore(t, 1, 1)
	var integer, real, absent *storage.Number
	if err := db.QueryRow("SELECT 9223372036854775807,1.0,NULL").Scan(&integer, &real, &absent); err != nil {
		t.Fatal(err)
	}
	sum, err := contract.SumNumbers([]json.Number{json.Number(*integer), json.Number(*integer)})
	if err != nil || sum != json.Number("18446744073709551614") || absent != nil {
		t.Fatal("integer overflow or unknown metric changed", sum, absent, err)
	}
	sum, err = contract.SumNumbers([]json.Number{"9007199254740992", json.Number(*real), "1"})
	if err != nil || sum != float64(9007199254740992) {
		t.Fatal("REAL promotion stopped rounding in row order", sum, err)
	}
}

func TestFilteredOperatorPageContinuesAfterExactCandidateWindow(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC()
	app.Clock = func() time.Time { return now }
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
		INSERT INTO issue_scout_settings(id) VALUES (1)`); err != nil {
		t.Fatal(err)
	}
	state, err := contract.Canonical(Start(MergedTarget, ReadyMode))
	if err != nil {
		t.Fatal(err)
	}
	stamp := timestamp(now)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	for index := range 2100 {
		item, execution := fmt.Sprintf("%032x", index+0x10000), fmt.Sprintf("%032x", index+0x20000)
		goal := "Other work"
		if index == 2005 {
			goal = "Find this needle"
		}
		request, err := contract.Canonical(map[string]any{"goal": goal, "target": "checked_in"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec("INSERT INTO work_items(id,repository_id,request_json,created_at) VALUES (?,'fixture',?,?)",
			item, request, stamp); err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec(`INSERT INTO executions
			(id,item_id,version,state_json,created_at,updated_at,queue_repository,ready_since)
			VALUES (?,?,1,?,?,?,'fixture',?)`, execution, item, state, stamp, stamp, now.UnixMilli()); err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec("INSERT INTO transition_history VALUES (?,1,NULL,'intake','{}',?,?)", execution, state, stamp); err != nil {
			t.Fatal(err)
		}
	}
	if err := tx.Commit(); err != nil {
		t.Fatal(err)
	}
	query := "needle"
	request := contract.OperatorQuery{Kind: "open", Limit: 1, Query: &query}
	response, err := app.OperatorList(context.Background(), request, ConditionalRead{Path: "/v1/operator/executions", Query: "q=needle&limit=1"})
	if err != nil {
		t.Fatal(err)
	}
	var first struct {
		Items []map[string]any `json:"items"`
		Next  *string          `json:"next_cursor"`
	}
	if err := json.Unmarshal(responseJSON(t, response.Body), &first); err != nil {
		t.Fatal(err)
	}
	if len(first.Items) != 0 || first.Next == nil {
		t.Fatal("empty filtered window dropped the bounded continuation", string(responseJSON(t, response.Body)))
	}
	request.Cursor = first.Next
	response, err = app.OperatorList(context.Background(), request, ConditionalRead{Path: "/v1/operator/executions", Query: "q=needle&limit=1&cursor=" + *first.Next})
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(responseJSON(t, response.Body), &first); err != nil {
		t.Fatal(err)
	}
	if len(first.Items) != 1 || first.Items[0]["goal"] != "Find this needle" || first.Next != nil {
		t.Fatal("continuation skipped a match beyond the 2000-candidate window", string(responseJSON(t, response.Body)))
	}
	if _, err := db.Exec(`UPDATE executions SET state_json=json_set(state_json,'$.status','completed','$.final_output',json('{}'))`); err != nil {
		t.Fatal(err)
	}
	// Closed pages run in reverse order, so put the match beyond their first window.
	closedQuery := fmt.Sprintf("%032x", 5+0x10000)
	request = contract.OperatorQuery{Kind: "closed", Limit: 1, Query: &closedQuery}
	filters, filter, err := operatorFilters(request)
	if err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		rows, next, err := operatorPage(tx, request, nil, filters, filter)
		if err != nil {
			return err
		}
		if len(rows) != 0 || next == nil {
			t.Fatal("closed filtered window lost its continuation", rows, next)
		}
		rows, next, err = operatorPage(tx, request, next, filters, filter)
		if err != nil {
			return err
		}
		if len(rows) != 1 || rows[0].ItemID != closedQuery || next != nil {
			t.Fatal("closed continuation skipped its match", rows, next)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestOperatorValidatorHashesEveryInputDeterministically(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC()
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA')`); err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		baseline := ""
		for round := range 20 {
			current := operatorContext{
				Pickup: pickupContext{
					Holds: map[string]string{"second": "held", "first": "held"},
					Captains: []pickupCaptain{{ID: "captain", Repositories: map[string]*string{"fixture": nil},
						RawPickup: json.RawMessage(`{"repositories":{"fixture":null},"opaque":{"number":999999999999999999999}}`)}},
				},
				Sessions: map[sessionKey]string{
					{"runtime", "second"}: "available", {"", "first"}: "missing",
				},
			}
			condition := ConditionalRead{Path: "/v1/operator/executions", Query: "limit=1"}
			scouting := map[string]any{"state": "due", "counts": map[string]int64{"needs_owner": 1}}
			tag, matched, err := operatorValidator(tx, now, current, condition, scouting)
			if err != nil {
				return err
			}
			if matched || round > 0 && tag != baseline {
				t.Fatal("unchanged maps produced a different validator", tag, baseline)
			}
			baseline = tag
			if round > 0 {
				continue
			}
			for _, test := range []struct {
				name   string
				change func()
				undo   func()
			}{
				{"path", func() { condition.Path += "/other" }, func() { condition.Path = "/v1/operator/executions" }},
				{"query", func() { condition.Query = "limit=2" }, func() { condition.Query = "limit=1" }},
				{"hold", func() { current.Pickup.Holds["third"] = "held" }, func() { delete(current.Pickup.Holds, "third") }},
				{"session availability", func() { current.Sessions[sessionKey{"", "first"}] = "available" },
					func() { current.Sessions[sessionKey{"", "first"}] = "missing" }},
				{"session runtime", func() { current.Sessions[sessionKey{"other", "first"}] = "missing" },
					func() { delete(current.Sessions, sessionKey{"other", "first"}) }},
				{"captain identity", func() { current.Pickup.Captains[0].ID = "other" },
					func() { current.Pickup.Captains[0].ID = "captain" }},
				{"opaque pickup", func() {
					current.Pickup.Captains[0].RawPickup = json.RawMessage(`{"repositories":{"fixture":null},"opaque":{"number":999999999999999999998}}`)
				},
					func() {
						current.Pickup.Captains[0].RawPickup = json.RawMessage(`{"repositories":{"fixture":null},"opaque":{"number":999999999999999999999}}`)
					}},
				{"scouting", func() { scouting["state"] = "running" }, func() { scouting["state"] = "due" }},
			} {
				t.Run(test.name, func(t *testing.T) {
					test.change()
					changed, _, err := operatorValidator(tx, now, current, condition, scouting)
					if err != nil || changed == baseline {
						t.Fatal("changed input did not invalidate", changed, err)
					}
					test.undo()
					restored, _, err := operatorValidator(tx, now, current, condition, scouting)
					if err != nil || restored != baseline {
						t.Fatal("restored input did not restore validator", restored, err)
					}
				})
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}
func TestOperatorValidatorIgnoresTickingAgesButKeepsDeadlinesAndOpaquePickup(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC().Truncate(time.Millisecond)
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
		UPDATE executions SET ready_since=? WHERE id='execution'`, now.Add(time.Second).UnixMilli()); err != nil {
		t.Fatal(err)
	}

	condition := ConditionalRead{Path: "/v1/operator/executions"}
	tags := []string{}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		for _, at := range []time.Time{now, now.Add(500 * time.Millisecond), now.Add(time.Second)} {
			current, err := operatorSnapshot(tx, at)
			if err != nil {
				return err
			}
			tag, _, err := operatorValidator(tx, at, current, condition, nil)
			if err != nil {
				return err
			}
			tags = append(tags, tag)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if tags[0] != tags[1] || tags[0] == tags[2] {
		t.Fatal("weak validator changed on age tick or ignored a newly due scheduling deadline", tags)
	}
	if _, err := db.Exec(`UPDATE captains SET pickup_json='{"repositories":{},"runner_id":null}' WHERE id='captain';
		UPDATE operator_change SET token='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'`); err != nil {
		t.Fatal(err)
	}
	if err := app.Store.Read(context.Background(), func(tx storage.Tx) error {
		current, err := operatorSnapshot(tx, now.Add(time.Second))
		if err != nil {
			return err
		}
		tag, _, err := operatorValidator(tx, now.Add(time.Second), current, condition, nil)
		if err == nil && tag == tags[2] {
			t.Fatal("opaque retained pickup value disappeared from validator material")
		}
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func TestOperatorWaitRefreshesWhenBuildingRequestExpires(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	requested := time.Now().UTC().Truncate(time.Millisecond)
	now := requested.Add(buildingReservationTTL - time.Second)
	stamp := timestamp(requested)
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
		UPDATE work_items SET request_json='{"goal":"Test Building wait expiry"}' WHERE id='up';
		UPDATE dispatch_settings SET paused=1;
		INSERT INTO writers (id,execution_id,item_id,captain_id,runtime,nonce,token_digest,state,created_at,confirmed_at,building,building_requested_at)
		VALUES ('writer','execution','up','captain','synthetic-runtime','nonce','digest','busy',?,?,0,?)`, stamp, stamp, stamp); err != nil {
		t.Fatal(err)
	}
	app.Clock = func() time.Time { return now }
	request := contract.OperatorQuery{Kind: "open", Limit: 10}
	condition := ConditionalRead{Path: "/v1/operator/executions"}
	read := func() OperatorResponse {
		t.Helper()
		result, err := app.OperatorList(t.Context(), request, condition)
		if err != nil {
			t.Fatal(err)
		}
		return result
	}
	checkWait := func(response OperatorResponse, want string) {
		t.Helper()
		if response.NotModified {
			t.Fatal("expected a fresh response")
		}
		for _, row := range response.Body.(map[string]any)["items"].([]OperatorSummary) {
			if row.ID == "execution" && row.WaitReason != nil && *row.WaitReason == want {
				if row.NextStep == nil || row.NextStep.Summary != want || row.NextStep.Actor.Kind != "writer" {
					t.Fatalf("expected the writer's next step to report %q, got %+v", want, row.NextStep)
				}
				if !strings.Contains(row.NextStep.Action, "retries") {
					t.Fatalf("expected an explicit retry, got %q", row.NextStep.Action)
				}
				return
			}
		}
		t.Fatalf("missing wait reason %q: %+v", want, response)
	}
	initial := read()
	checkWait(initial, "Dispatch is paused")
	condition.IfNoneMatch = initial.ETag
	if !read().NotModified {
		t.Fatal("unchanged wait did not return a conditional hit")
	}
	now = requested.Add(buildingReservationTTL)
	checkWait(read(), expiredBuildingRequest)
}

func TestOperatorPickupRefreshesWhenEndingCaptainBecomesStale(t *testing.T) {
	app, db := writerStore(t, 2, 1)
	now := time.Now().UTC().Truncate(time.Millisecond)
	heartbeat := timestamp(now)
	if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
			UPDATE work_items SET request_json='{"goal":"Test stale pickup"}' WHERE id='up';
			UPDATE captains SET state='ending', ending_at=?, heartbeat_at=?,
			pickup_json='{"repositories":{"fixture":null},"runtime":"runtime-a"}' WHERE id='captain'`, heartbeat, heartbeat); err != nil {
		t.Fatal(err)
	}
	app.Clock = func() time.Time { return now }
	ctx := context.Background()
	request := contract.OperatorQuery{Kind: "open", Limit: 10}
	condition := ConditionalRead{Path: "/v1/operator/executions"}
	read := func() OperatorResponse {
		t.Helper()
		result, err := app.OperatorList(ctx, request, condition)
		if err != nil {
			t.Fatal(err)
		}
		return result
	}
	pickup := func(response OperatorResponse) PickupDecision {
		t.Helper()
		for _, row := range response.Body.(map[string]any)["items"].([]OperatorSummary) {
			if row.ID == "execution" && row.Pickup != nil {
				return *row.Pickup
			}
		}
		t.Fatal("missing queued execution pickup", response)
		return PickupDecision{}
	}
	initial := read()
	before := pickup(initial)
	if before.Code != "no_captain" || before.Reason == nil || strings.Contains(*before.Reason, heartbeat) {
		t.Fatal("live ending Captain was reported stale or eligible", before)
	}
	condition.IfNoneMatch = initial.ETag
	if !read().NotModified {
		t.Fatal("unchanged pickup did not return a conditional hit")
	}
	now = now.Add(min(captainHeartbeatTimeout, captainHandoffGrace))
	refreshed := read()
	if refreshed.NotModified || refreshed.ETag == initial.ETag {
		t.Fatal("stale pickup was hidden by the old validator", refreshed)
	}
	after := pickup(refreshed)
	if after.Eligible || after.Code != "no_captain" || after.Reason == nil ||
		!strings.Contains(*after.Reason, "Captain captain (runtime-a)") || !strings.Contains(*after.Reason, heartbeat) ||
		!strings.Contains(after.Trigger, "Complete the handoff from Captain captain (runtime-a) and heartbeat its active successor") {
		t.Fatal("stale ending Captain did not explain how to restore pickup", after)
	}
}

func TestNoneMatchParsesEntityTagLists(t *testing.T) {
	tag := `W/"abc"`
	for header, want := range map[string]bool{
		`"abc"`: true, `W/"abc"`: true, `*`: true, ` "x", W/"abc"`: true, `"a,b", "abc"`: true,
		`"a,b"`: false, `W/*`: false, `abc`: false, `"abc`: false, `"x" "abc"`: false, ``: false,
		`"abc"junk`: false, `*, "x"`: false, `"abc", *`: false, `"abc",`: true,
	} {
		if got := noneMatch(header, tag); got != want {
			t.Errorf("noneMatch(%q) = %v, want %v", header, got, want)
		}
	}
}

func TestNeedsYouCountsExactlyTheItemsWhoseNextStepIsTheOwners(t *testing.T) {
	cancelled := Cancelled
	for _, test := range []struct {
		name, trigger     string
		stopping, pending *Status
		live              bool
		want              int64
	}{
		{name: "question for the owner", trigger: "owner reply", live: true, want: 1},
		{name: "question without a writer", trigger: "owner reply", want: 1},
		{name: "question while the writer stops", trigger: "owner reply", stopping: &cancelled, live: true},
		{name: "question while a Captain records the stop", trigger: "owner reply", stopping: &cancelled},
		{name: "question while the final record is saved", trigger: "owner reply", pending: &cancelled},
		{name: "question for a Captain", trigger: captainReply},
		{name: "question for a Captain while the writer stops", trigger: captainReply, stopping: &cancelled, live: true},
		{name: "five failures before waits named a Captain", trigger: "owner intervention"},
		{name: "five failures with a live writer", trigger: "owner intervention", live: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			app, db := writerStore(t, 2, 1)
			ctx := t.Context()
			if _, err := db.Exec(`INSERT INTO operator_change VALUES ('AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA');
				INSERT INTO issue_scout_settings(id) VALUES (1);
				UPDATE work_items SET request_json='{"goal":"Ask","target":"checked_in"}'`); err != nil {
				t.Fatal(err)
			}
			if test.live {
				if _, err := app.RegisterWriter(ctx, "up", "execution", contract.WriterRegistration{ExpectedVersion: "1",
					CaptainID: "captain", Runtime: "codex", Nonce: "needs-you-count-0001", TokenDigest: contract.Digest("needs")}); err != nil {
					t.Fatal(err)
				}
			}
			state := Start(MergedTarget, ReadyMode)
			state.Status, state.Wait = WaitingForInput, &Wait{"Which one?", test.trigger}
			state.Stopping, state.PendingOutput = test.stopping, test.pending
			text, err := contract.Canonical(state)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := db.Exec("UPDATE executions SET state_json=?,updated_at=? WHERE id='execution'", text, timestamp(time.Now())); err != nil {
				t.Fatal(err)
			}
			overview, err := app.OperatorOverview(ctx, ConditionalRead{})
			if err != nil {
				t.Fatal(err)
			}
			count := overview.Body.(map[string]any)["sections"].(map[string]int64)["needs_you"]
			list, err := app.OperatorList(ctx, contract.OperatorQuery{Kind: "open", Limit: 25}, ConditionalRead{})
			if err != nil {
				t.Fatal(err)
			}
			encoded, err := json.Marshal(list.Body)
			if err != nil {
				t.Fatal(err)
			}
			var page struct {
				Items []struct {
					ID       string `json:"id"`
					NextStep struct {
						Actor struct {
							Kind string `json:"kind"`
						} `json:"actor"`
					} `json:"next_step"`
				} `json:"items"`
			}
			if err := json.Unmarshal(encoded, &page); err != nil {
				t.Fatal(err)
			}
			rows, found := int64(0), false
			for _, item := range page.Items {
				found = found || item.ID == "execution"
				if item.NextStep.Actor.Kind == "owner" {
					rows++
				}
			}
			if !found || count != test.want || rows != test.want {
				t.Fatalf("counted %d and listed %d for the owner, want %d: %s", count, rows, test.want, encoded)
			}
		})
	}
}
