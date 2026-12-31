// Package application owns intake/receipt orchestration and domain checks.
// HTTP, process launch, and driver error classification do not belong here.
package application

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type Missing struct{ Message string }

func (e *Missing) Error() string { return e.Message }

type Conflict struct{ Message string }

func (e *Conflict) Error() string { return e.Message }

type Forbidden struct{ Message string }

func (e *Forbidden) Error() string { return e.Message }

type BadRequest struct{ Message string }

func (e *BadRequest) Error() string { return e.Message }

type App struct {
	Store       storage.Store
	Clock       func() time.Time
	ID          func() (string, error)
	afterIntent func() // test-only barrier after the intent commits, never wire/config input

	captainActivityMu sync.Mutex
	inventories       inventoryCache
}

func New(store storage.Store) *App {
	return &App{Store: store, Clock: time.Now, ID: randomID}
}

func randomID() (string, error) {
	var value [16]byte
	if _, err := rand.Read(value[:]); err != nil {
		return "", err
	}
	value[6] = value[6]&0x0f | 0x40
	value[8] = value[8]&0x3f | 0x80
	return hex.EncodeToString(value[:]), nil
}

func timestamp(now time.Time) string {
	return now.UTC().Format("2006-01-02T15:04:05.000000+00:00")
}

// EncodedResponse is a complete JSON response, including a stored receipt replay.
// The transport writes it verbatim rather than invoking a JSON marshaler again.
type EncodedResponse struct {
	JSON []byte
	// Only fresh mutations may trigger phase-two finalization.
	execution *storage.Execution
	// Set only for a freshly saved idempotency receipt, so phase two can
	// record the response it actually returns.
	receipt *receiptRef
}

type receiptRef struct {
	scope, key, response string
}

func encodeResponse(value any) (EncodedResponse, error) {
	data, err := json.Marshal(value)
	response := EncodedResponse{JSON: data}
	switch value := value.(type) {
	case storage.Execution:
		response.execution = &value
	case writerBinding:
		response.execution = &value.Execution
	}
	return response, err
}

func storedResponse(text string) (any, error) {
	return EncodedResponse{JSON: []byte(text)}, nil
}

func (a *App) Register(ctx context.Context, request contract.Registration) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if err := tx.Register(request.ID, request.Remote, timestamp(a.Clock())); err != nil {
			return err
		}
		repository, err := tx.Repository(request.ID)
		if err == storage.ErrNotFound || (err == nil && repository.Remote != request.Remote) {
			return &Conflict{"Repository ID or remote is already registered"}
		}
		if err != nil {
			return err
		}
		result = repository
		return nil
	})
	return result, err
}

func (a *App) Repositories(ctx context.Context) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		repositories, err := tx.Repositories()
		if err != nil {
			return err
		}
		result = repositories
		return nil
	})
	return result, err
}

func (a *App) Inspect(ctx context.Context, itemID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		result, err = inspect(tx, itemID)
		return err
	})
	return result, err
}

func inspect(tx storage.Tx, itemID string) (any, error) {
	item, err := tx.Item(itemID)
	if err == storage.ErrNotFound {
		return nil, &Missing{"Work item not found"}
	}
	if err != nil {
		return nil, err
	}
	execution, err := tx.CurrentExecution(itemID)
	if err == storage.ErrNotFound {
		return nil, &Missing{"Work item not found"}
	}
	if err != nil {
		return nil, err
	}
	value, _, err := contract.Decode([]byte(item.Request))
	if err != nil {
		return nil, err
	}
	body, ok := contract.ObjectValues(value)
	if !ok {
		return nil, errors.New("Stored item request is not an object")
	}
	links, err := tx.Links(itemID)
	if err != nil {
		return nil, err
	}
	reply, err := tx.LatestReply(execution.ID)
	if err != nil {
		return nil, err
	}
	body["id"] = item.ID
	body["created_at"] = item.CreatedAt
	body["dependencies"] = links
	body["execution"] = execution
	body["last_reply"] = reply
	goal, _ := body["goal"].(string)
	body["writer_session_name"] = writerSessionName(goal)
	return body, nil
}

func (a *App) Intake(ctx context.Context, request contract.Intake, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = a.intake(tx, request, key)
		return err
	})
	return result, err
}

func (a *App) intake(tx storage.Tx, request contract.Intake, key *string) (any, error) {
	// Resolve before fingerprinting so an ID and its GitHub name share one receipt.
	repositoryID, err := resolveRepository(tx, request.RepositoryID)
	if err != nil {
		return nil, err
	}
	request.RepositoryID = repositoryID
	material := request.Material()
	current, err := contract.Canonical(material)
	if err != nil {
		return nil, err
	}
	material["runner_affinity"] = nil
	compatible, err := contract.Canonical(material)
	if err != nil {
		return nil, err
	}
	if key != nil {
		receipt, err := tx.Receipt("intake", *key)
		if err == nil {
			issue := request.SourceIssue
			stableIssueKey := issue != nil && *key == githubIssueKey(repositoryID, issue.Repository, strconv.FormatInt(issue.Number, 10))
			if receipt.Digest != contract.Digest(compatible) && receipt.Digest != contract.Digest(current) &&
				!(stableIssueKey && legacyIssueReceipt(request, receipt.Digest)) {
				if stableIssueKey {
					itemID, err := tx.ScoutIntakeItem(*key, repositoryID)
					if err != nil {
						return nil, err
					}
					if itemID != nil {
						return nil, &Conflict{"GitHub issue already imported as item " + *itemID + "; inspect it before using a new key"}
					}
				}
				return nil, &Conflict{"Idempotency key was already used with a different request"}
			}
			// Do not inspect mutable item state or rewrite the receipt.
			return storedResponse(receipt.Response)
		}
		if err != storage.ErrNotFound {
			return nil, err
		}
	}
	result, err := a.create(tx, request)
	if err != nil {
		return nil, err
	}
	if key != nil {
		response, err := encodeResponse(result)
		if err != nil {
			return nil, err
		}
		if err := tx.SaveReceipt("intake", *key, contract.Digest(compatible), string(response.JSON)); err != nil {
			return nil, err
		}
		return response, nil
	}
	return result, nil
}

func legacyIssueReceipt(request contract.Intake, digest string) bool {
	request.SourceIssue = nil
	material := request.Material()
	current, err := contract.Canonical(material)
	if err != nil {
		return false
	}
	material["runner_affinity"] = nil
	legacy, err := contract.Canonical(material)
	return err == nil && (digest == contract.Digest(current) || digest == contract.Digest(legacy))
}

func (a *App) create(tx storage.Tx, request contract.Intake) (any, error) {
	repository, err := tx.Repository(request.RepositoryID)
	if err != nil {
		if err == storage.ErrNotFound {
			return nil, &Missing{"Repository not registered"}
		}
		return nil, err
	}
	if issue := request.SourceIssue; issue != nil {
		name := githubRepository(repository.Remote)
		if name == nil || !strings.EqualFold(*name, issue.Repository) {
			return nil, &Conflict{"Source issue must belong to the registered GitHub repository"}
		}
	}
	itemID, err := a.ID()
	if err != nil {
		return nil, err
	}
	if Target(request.Target) != ReportTarget {
		itemID = branchItemID(itemID, request.Goal)
	}
	body := request.Material()
	delete(body, "dependencies")
	if request.QuarantineMonitor != nil {
		body["target_branch"] = "main"
	}
	if request.Label == nil {
		delete(body, "label")
	}
	text, err := contract.Canonical(body)
	if err != nil {
		return nil, err
	}
	if err := tx.InsertItem(storage.Item{ID: itemID, RepositoryID: request.RepositoryID, Request: text, CreatedAt: timestamp(a.Clock())}); err != nil {
		return nil, err
	}
	if len(request.Dependencies) > 0 {
		if err := replaceDependencies(tx, itemID, request.Dependencies); err != nil {
			return nil, err
		}
	}
	priority, err := requestPriority(body)
	if err != nil {
		return nil, err
	}
	if _, err := a.createExecution(tx, itemID, request.RepositoryID, Target(request.Target), PublicationMode(request.PublicationMode), priority, nil, request.Actor, request.QuarantineMonitor); err != nil {
		return nil, err
	}
	return inspect(tx, itemID)
}

func (a *App) createExecution(tx storage.Tx, itemID, repositoryID string, target Target, mode PublicationMode, priority int, previousID *string, actor string, monitor *contract.QuarantineMonitor) (string, error) {
	executionID, err := a.ID()
	if err != nil {
		return "", err
	}
	initial := Start(target, mode)
	if monitor != nil {
		initial = startSoak(initial, *monitor, a.Clock())
	}
	state, err := contract.Canonical(initial)
	if err != nil {
		return "", err
	}
	record := map[string]any{}
	if actor != "" {
		record["actor"] = actor
	}
	details, err := contract.Canonical(record)
	if err != nil {
		return "", err
	}
	now := a.Clock()
	if err := tx.InsertExecution(executionID, itemID, state, details, timestamp(now), repositoryID, priority, now.UnixMilli(), previousID); err != nil {
		return "", err
	}
	if err := refreshWait(tx, itemID, executionID, now.UnixMilli()); err != nil {
		return "", err
	}
	return executionID, nil
}
