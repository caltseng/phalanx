// Package cloudtasks creates maintenance wakes with the Cloud Tasks REST API
// using the runtime's metadata-server credentials, never stored keys.
package cloudtasks

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
)

const (
	defaultEndpoint = "https://cloudtasks.googleapis.com"
	defaultTokenURL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
	// Cloud Tasks waits this long for the receiver before retrying a delivery.
	dispatchDeadline = "60s"
	createTimeout    = 3 * time.Second
)

// Dispatcher implements application.WakeDispatcher for one pinned queue,
// target origin, audience and task identity.
type Dispatcher struct {
	Queue          string // projects/<project>/locations/<location>/queues/<queue>
	Audience       string // canonical https service origin
	Target         string // Audience plus the receiver path
	ServiceAccount string // dedicated task identity email
	Endpoint       string // empty uses Cloud Tasks
	TokenURL       string // empty uses the metadata server
	Client         *http.Client

	mu      sync.Mutex
	token   string
	expires time.Time
}

var _ application.WakeDispatcher = (*Dispatcher)(nil)

func (d *Dispatcher) client() *http.Client {
	if d.Client != nil {
		return d.Client
	}
	return http.DefaultClient
}

func (d *Dispatcher) accessToken(ctx context.Context) (string, error) {
	d.mu.Lock()
	if d.token != "" && time.Now().Before(d.expires) {
		token := d.token
		d.mu.Unlock()
		return token, nil
	}
	d.mu.Unlock()
	endpoint := d.TokenURL
	if endpoint == "" {
		endpoint = defaultTokenURL
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return "", err
	}
	request.Header.Set("Metadata-Flavor", "Google")
	response, err := d.client().Do(request)
	if err != nil {
		return "", errors.New("runtime credentials unreachable")
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 64<<10))
	if err != nil || response.StatusCode != http.StatusOK {
		return "", errors.New("runtime credentials returned HTTP " + strconv.Itoa(response.StatusCode))
	}
	var body struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int64  `json:"expires_in"`
	}
	if json.Unmarshal(data, &body) != nil || body.AccessToken == "" {
		return "", errors.New("invalid runtime credentials")
	}
	d.mu.Lock()
	d.token, d.expires = body.AccessToken, time.Now().Add(time.Duration(body.ExpiresIn)*time.Second-time.Minute)
	d.mu.Unlock()
	return body.AccessToken, nil
}

// CreateWake creates the task named by the reserved generation. Only HTTP 200
// confirms creation; ALREADY_EXISTS can mean a deleted task and is a failure.
func (d *Dispatcher) CreateWake(ctx context.Context, creation application.WakeCreation) error {
	ctx, cancel := context.WithTimeout(ctx, createTimeout)
	defer cancel()
	token, err := d.accessToken(ctx)
	if err != nil {
		return err
	}
	data, err := json.Marshal(map[string]any{"task": map[string]any{
		"name":             d.Queue + "/tasks/" + creation.Generation,
		"scheduleTime":     creation.Deadline.UTC().Format(time.RFC3339Nano),
		"dispatchDeadline": dispatchDeadline,
		"httpRequest": map[string]any{
			"httpMethod": "POST",
			"url":        d.Target,
			"oidcToken":  map[string]any{"serviceAccountEmail": d.ServiceAccount, "audience": d.Audience},
		},
	}})
	if err != nil {
		return err
	}
	endpoint := d.Endpoint
	if endpoint == "" {
		endpoint = defaultEndpoint
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint+"/v2/"+d.Queue+"/tasks", bytes.NewReader(data))
	if err != nil {
		return err
	}
	request.Header.Set("Authorization", "Bearer "+token)
	request.Header.Set("Content-Type", "application/json")
	response, err := d.client().Do(request)
	if err != nil {
		return errors.New("Cloud Tasks unreachable")
	}
	defer response.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 64<<10))
	if response.StatusCode == http.StatusUnauthorized {
		d.mu.Lock()
		if d.token == token {
			d.token = ""
		}
		d.mu.Unlock()
	}
	if response.StatusCode != http.StatusOK {
		// Status only: response bodies may echo request details.
		return errors.New("Cloud Tasks create returned HTTP " + strconv.Itoa(response.StatusCode))
	}
	return nil
}
