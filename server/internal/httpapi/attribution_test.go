package httpapi

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/testdb"
)

// Owner writes record the authenticated principal, not a body-claimed role.
func TestOwnerWritesRecordAuthenticatedActor(t *testing.T) {
	f := newGoogleFixture(t)
	app, path := fixtureAppDatabase(t)
	f.handler.App = app
	db := testdb.Open(t, path)
	if _, err := db.Exec(`INSERT INTO issue_scout_settings(id) VALUES (1)`); err != nil {
		t.Fatal(err)
	}
	session := f.signIn()
	keys := 0
	send := func(t *testing.T, method, path, body string, browser bool) *httptest.ResponseRecorder {
		t.Helper()
		r := httptest.NewRequest(method, "https://phalanx.example"+path, strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		keys++
		r.Header.Set("Idempotency-Key", "attribution-"+strconv.Itoa(keys))
		if browser {
			r.AddCookie(session)
			r.Header.Set("Origin", "https://phalanx.example")
		} else {
			r.Header.Set("Authorization", "Bearer "+f.handler.Owner)
		}
		w := httptest.NewRecorder()
		f.handler.ServeHTTP(w, r)
		if w.Code >= 300 {
			t.Fatalf("%s %s: %d %s", method, path, w.Code, w.Body.String())
		}
		return w
	}
	const google, token = "google:owner@example.com", "owner"
	for _, tt := range []struct {
		name    string
		browser bool
		want    string
	}{{"google session", true, google}, {"owner token", false, token}} {
		t.Run(tt.name, func(t *testing.T) {
			var item struct {
				ID        string `json:"id"`
				Execution struct {
					ID string `json:"id"`
				} `json:"execution"`
			}
			w := send(t, "POST", "/v1/items", `{"repository_id":"fixture","goal":"Attributed","target":"checked_in"}`, tt.browser)
			if err := json.Unmarshal(w.Body.Bytes(), &item); err != nil || item.Execution.ID == "" {
				t.Fatal(err, w.Body.String())
			}
			executionPath := "/v1/items/" + item.ID + "/executions/" + item.Execution.ID
			send(t, "PATCH", executionPath, `{"expected_version":1,"goal":"Steered","steered_by":"captain"}`, tt.browser)
			waitForInput(t, db, item.Execution.ID, 3)
			send(t, "POST", executionPath+"/reply", `{"expected_version":3,"answer":"Yes","answered_by":"captain"}`, tt.browser)
			for _, event := range []string{"intake", "steer", "reply"} {
				if got := historyActor(t, db, item.Execution.ID, event); got != tt.want {
					t.Errorf("%s actor %q, want %q", event, got, tt.want)
				}
			}
			if got := historyField(t, db, item.Execution.ID, "reply", "answered_by"); got != "captain" {
				t.Errorf("declared answered_by role %q not preserved", got)
			}
			var revision int64
			if err := db.QueryRow(`SELECT revision FROM issue_scout_settings WHERE id=1`).Scan(&revision); err != nil {
				t.Fatal(err)
			}
			send(t, "PUT", "/v1/issue-scout/settings", `{"expected_revision":`+strconv.FormatInt(revision, 10)+
				`,"enabled":false,"cadence_minutes":60,"author_login":"synthetic-author","author_id":9001,"repositories":["fixture"]}`, tt.browser)
			var changedBy string
			if err := db.QueryRow(`SELECT changed_by FROM issue_scout_settings WHERE id=1`).Scan(&changedBy); err != nil || changedBy != tt.want {
				t.Errorf("scout changed_by %q, want %q (%v)", changedBy, tt.want, err)
			}
		})
	}
	if code := f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil).Code; code != 200 {
		t.Fatalf("session no longer authenticates: %d", code)
	}
}

// waitForInput moves a queued execution to an owner question at version.
func waitForInput(t *testing.T, db *sql.DB, executionID string, version int) {
	t.Helper()
	var raw string
	if err := db.QueryRow(`SELECT state_json FROM executions WHERE id=?`, executionID).Scan(&raw); err != nil {
		t.Fatal(err)
	}
	var state map[string]any
	if err := json.Unmarshal([]byte(raw), &state); err != nil {
		t.Fatal(err)
	}
	state["status"] = "waiting_for_input"
	encoded, _ := json.Marshal(state)
	if _, err := db.Exec(`UPDATE executions SET state_json=?,version=? WHERE id=?`, string(encoded), version, executionID); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO transition_history (execution_id,version,attempt_id,event,details_json,state_json,created_at)
		VALUES (?,?,NULL,'result',?,?,'2026-12-04T00:00:00.000000+00:00')`, executionID, version,
		`{"question":{"prompt":"Proceed?","options":["Yes","No"]}}`, string(encoded)); err != nil {
		t.Fatal(err)
	}
}

func historyField(t *testing.T, db *sql.DB, executionID, event, field string) string {
	t.Helper()
	var raw string
	if err := db.QueryRow(`SELECT details_json FROM transition_history WHERE execution_id=? AND event=? ORDER BY version DESC LIMIT 1`,
		executionID, event).Scan(&raw); err != nil {
		t.Fatal(event, err)
	}
	var details map[string]any
	if err := json.Unmarshal([]byte(raw), &details); err != nil {
		t.Fatal(err)
	}
	value, _ := details[field].(string)
	return value
}

func historyActor(t *testing.T, db *sql.DB, executionID, event string) string {
	return historyField(t, db, executionID, event, "actor")
}
