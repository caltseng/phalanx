package cloudtasks

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
)

func TestCreateWakeNamesTaskAndConfirmsOnlyCreation(t *testing.T) {
	var tokens, creates int
	var body map[string]any
	var authorization string
	status := http.StatusOK
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/token" {
			tokens++
			if r.Header.Get("Metadata-Flavor") != "Google" {
				w.WriteHeader(http.StatusForbidden)
				return
			}
			json.NewEncoder(w).Encode(map[string]any{"access_token": "access-" + string(rune('0'+tokens)), "expires_in": 3600})
			return
		}
		creates++
		authorization = r.Header.Get("Authorization")
		if r.Method != http.MethodPost || r.URL.Path != "/v2/projects/p-123/locations/us-central1/queues/wake/tasks" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		body = nil
		json.NewDecoder(r.Body).Decode(&body)
		w.WriteHeader(status)
		w.Write([]byte(`{"error":{"message":"secret detail"}}`))
	}))
	defer server.Close()
	d := &Dispatcher{Queue: "projects/p-123/locations/us-central1/queues/wake", Audience: "https://svc.a.run.app",
		Target: "https://svc.a.run.app/internal/maintenance", ServiceAccount: "wake@p-123.iam.gserviceaccount.com",
		Endpoint: server.URL, TokenURL: server.URL + "/token", Client: server.Client()}
	deadline := time.Date(2027, 1, 2, 3, 4, 5, 6, time.FixedZone("x", 3600))
	creation := application.WakeCreation{Generation: "0123456789abcdef0123456789abcdef", Deadline: deadline}
	if err := d.CreateWake(context.Background(), creation); err != nil {
		t.Fatal(err)
	}
	task := body["task"].(map[string]any)
	request := task["httpRequest"].(map[string]any)
	oidc := request["oidcToken"].(map[string]any)
	if task["name"] != d.Queue+"/tasks/"+creation.Generation || task["scheduleTime"] != "2027-01-02T02:04:05.000000006Z" ||
		request["url"] != d.Target || request["httpMethod"] != "POST" || request["body"] != nil || request["headers"] != nil ||
		oidc["serviceAccountEmail"] != d.ServiceAccount || oidc["audience"] != d.Audience || authorization != "Bearer access-1" {
		t.Fatalf("task %v authorization %q", body, authorization)
	}
	// ALREADY_EXISTS may be a deleted task; it never confirms creation.
	status = http.StatusConflict
	err := d.CreateWake(context.Background(), creation)
	if err == nil || strings.Contains(err.Error(), "secret") {
		t.Fatalf("conflict: %v", err)
	}
	// An authorization failure drops the cached token for the next attempt.
	status = http.StatusUnauthorized
	if d.CreateWake(context.Background(), creation) == nil {
		t.Fatal("unauthorized create confirmed")
	}
	status = http.StatusOK
	if err := d.CreateWake(context.Background(), creation); err != nil || tokens != 2 || authorization != "Bearer access-2" {
		t.Fatalf("refreshed token: %v %d %q", err, tokens, authorization)
	}
}
