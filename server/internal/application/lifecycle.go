package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func readState(data json.RawMessage) (State, error) {
	state, _, err := decodeStoredState(data, false)
	return state, err
}

func decodeStoredState(data json.RawMessage, allowNullMode bool) (State, *PublicationMode, error) {
	state := State{Status: Queued, PublicationMode: ReadyMode}
	defaults := struct {
		*State
		Status          *Status          `json:"status"`
		PublicationMode *PublicationMode `json:"publication_mode"`
	}{&state, &state.Status, &state.PublicationMode}
	if err := json.Unmarshal(data, &defaults); err != nil {
		return State{}, nil, err
	}
	if defaults.Status == nil || defaults.PublicationMode == nil && !allowNullMode {
		return State{}, nil, errors.New("Invalid null stored execution default")
	}
	state.Status = *defaults.Status
	mode := ReadyMode
	if defaults.PublicationMode != nil {
		mode = *defaults.PublicationMode
	}
	state.PublicationMode = mode
	if err := validateStoredState(state); err != nil {
		return State{}, nil, err
	}
	return state, defaults.PublicationMode, nil
}

func validateStoredState(state State) error {
	for _, wait := range []*Wait{state.Wait, state.ExternalHold} {
		if wait != nil {
			if _, err := newWait(wait.Reason, wait.Trigger); err != nil {
				return err
			}
		}
	}
	switch state.Target {
	case ReportTarget, ReadyTarget, MergedTarget:
	default:
		return errors.New("Invalid stored execution target")
	}
	switch state.Stage {
	case Development, SelfReview, ReportDrafting, ReportReview, ReportStorage, Publication, Delivery:
	default:
		return errors.New("Invalid stored execution stage")
	}
	switch state.Status {
	case Queued, Running, WaitingForInput, WaitingForExternal, Completed, Failed, Cancelled:
	default:
		return errors.New("Invalid stored execution status")
	}
	if state.PublicationMode != ReadyMode && state.PublicationMode != DraftMode {
		return errors.New("Invalid stored publication mode")
	}
	for _, status := range []*Status{state.Stopping, state.PendingOutput} {
		if status != nil {
			switch *status {
			case Queued, Running, WaitingForInput, WaitingForExternal, Completed, Failed, Cancelled:
			default:
				return errors.New("Invalid stored execution intent")
			}
		}
	}
	if Terminal(state.Status) != (state.FinalOutput != nil) {
		return errors.New("Exactly one final output is required on terminal executions")
	}
	return nil
}

func checkCurrent(tx storage.Tx, itemID, executionID string, version json.Number) (storage.Execution, State, error) {
	row, err := tx.CurrentExecution(itemID)
	if err == storage.ErrNotFound {
		return row, State{}, &Missing{"Work item not found"}
	}
	if err != nil {
		return row, State{}, err
	}
	if row.ID != executionID || strconv.FormatInt(row.Version, 10) != string(version) {
		return row, State{}, &Conflict{"Execution or state version has changed"}
	}
	state, err := readState(row.State)
	return row, state, err
}

func (a *App) apply(tx storage.Tx, itemID string, row storage.Execution, state State, event Event,
	details any, options DecisionOptions, attemptID *string, retryAt *int64) (storage.Execution, error) {
	next, err := Decide(state, event, options)
	if err != nil {
		return storage.Execution{}, err
	}
	if event == SoakObserved && next.Soak == state.Soak {
		return row, nil
	}
	if event == Result {
		resultDetails, ok := details.(map[string]any)
		if !ok {
			return storage.Execution{}, errors.New("Result history details are not an object")
		}
		if (state.Stage == SelfReview && next.Stage == Development && present(next.Findings)) ||
			(state.Stage == ReportReview && next.Stage == ReportDrafting) {
			question, err := stalledRework(tx, row.ID, next)
			if err != nil {
				return storage.Execution{}, err
			}
			if question != nil {
				resultDetails["outcome"], resultDetails["question"] = NeedsInput, question
				prompt, ok := question["prompt"].(string)
				if !ok {
					return storage.Execution{}, errors.New("Recovery question has no text prompt")
				}
				resume := state
				if state.Stage == ReportReview {
					resume = next
				}
				next, err = waiting(resume, WaitingForInput, &Wait{prompt, "owner reply"})
				if err != nil {
					return storage.Execution{}, err
				}
			}
		}
		hasQuestion := resultDetails["question"] != nil
		if next.Status == WaitingForInput {
			if !hasQuestion && options.Outcome == NeedsInput {
				return storage.Execution{}, &Conflict{"A structured question and handoff are required for an input wait"}
			}
		} else if hasQuestion {
			return storage.Execution{}, &Conflict{"This result does not open an input wait"}
		}
	}
	stateJSON, err := contract.Canonical(next)
	if err != nil {
		return storage.Execution{}, err
	}
	detailsJSON, err := contract.Canonical(details)
	if err != nil {
		return storage.Execution{}, err
	}
	now := a.Clock()
	var readySince *int64
	if next.Status == Queued {
		value := now.UnixMilli()
		if retryAt != nil {
			value = *retryAt
		}
		readySince = &value
	}
	retryCount := row.RetryCount
	if next.Stage != state.Stage {
		retryCount = 0
	}
	if event == Retry || retryAt != nil {
		retryCount++
	}
	if event == ReadyRevoked {
		readySince, retryAt = row.ReadySince, row.RetryAt
	}
	if err := tx.UpdateExecution(row.ID, row.Version, stateJSON, timestamp(now), readySince, retryAt, retryCount); err != nil {
		return storage.Execution{}, err
	}
	if err := tx.RecordHistory(row.ID, row.Version+1, attemptID, string(event), detailsJSON, stateJSON, timestamp(now)); err != nil {
		return storage.Execution{}, err
	}
	if state.PendingOutput == nil && next.PendingOutput != nil {
		if err := tx.EnqueueFinalization(row.ID, row.Version+1); err != nil {
			return storage.Execution{}, err
		}
	}
	if attemptID != nil && event != Claim {
		if err := tx.EndAttempt(*attemptID, timestamp(now)); err != nil {
			return storage.Execution{}, err
		}
	}
	if next.Status == Queued {
		if err := refreshWait(tx, itemID, row.ID, now.UnixMilli()); err != nil {
			return storage.Execution{}, err
		}
	}
	changed, err := evidenceChanged(state, next)
	if err != nil {
		return storage.Execution{}, err
	}
	if changed {
		if err := refreshDependents(tx, itemID, "", now); err != nil {
			return storage.Execution{}, err
		}
	}
	return tx.Execution(itemID, row.ID)
}

func replay(tx storage.Tx, scope string, key *string, payload any, perform func() (any, error)) (any, error) {
	if key == nil {
		return perform()
	}
	material, err := contract.Canonical(payload)
	if err != nil {
		return nil, err
	}
	receipt, err := tx.Receipt(scope, *key)
	if err == nil {
		if receipt.Digest != contract.Digest(material) {
			return nil, &Conflict{"Idempotency key was already used with a different request"}
		}
		return storedResponse(receipt.Response)
	}
	if err != storage.ErrNotFound {
		return nil, err
	}
	result, err := perform()
	if err != nil {
		return nil, err
	}
	response, err := encodeResponse(result)
	if err != nil {
		return nil, err
	}
	if err := tx.SaveReceipt(scope, *key, contract.Digest(material), string(response.JSON)); err != nil {
		return nil, err
	}
	response.receipt = &receiptRef{scope, *key, string(response.JSON)}
	return response, nil
}

func (a *App) RequestStop(ctx context.Context, itemID, executionID string, request contract.Cancellation,
	event Event, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		scope := "cancel"
		if event == CloseFailure {
			scope = "close-failure"
		}
		result, err = replay(tx, scope+":"+itemID+":"+executionID, key, request, func() (any, error) {
			row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
			if err != nil {
				return nil, err
			}
			details := map[string]any{"reason": request.Reason}
			if event != Cancel && (request.DropDependentEdges || request.CascadeCancel) {
				return nil, &Conflict{"Dependent disposition is only valid for cancellation"}
			}
			if request.ReasonCategory != "" || len(request.SupersededBy) > 0 {
				if event != Cancel {
					return nil, &Conflict{"Cancellation metadata is only valid for cancellation"}
				}
				category := request.ReasonCategory
				if category == "" {
					category = "superseded"
				}
				details["reason_category"] = category
				for _, id := range request.SupersededBy {
					if id == itemID {
						return nil, &Conflict{"A replacement must be a different item"}
					}
					if _, err := tx.Item(id); err == storage.ErrNotFound {
						return nil, &Missing{"Replacement item not found: " + id}
					} else if err != nil {
						return nil, err
					}
				}
				if len(request.SupersededBy) > 0 {
					details["superseded_by"] = request.SupersededBy
				}
			}
			if request.RepairRetirement {
				if err := checkRepairRetirement(tx, itemID, executionID, state, event); err != nil {
					return nil, err
				}
				state.RepairRetired = true
				details["repair_retirement"] = true
			}
			if event == Cancel {
				if _, err := Decide(state, event, DecisionOptions{}); err != nil {
					return nil, err
				}
				if err := a.disposeDependents(tx, itemID, request, details); err != nil {
					return nil, err
				}
			}
			return a.applyRequestedStop(tx, itemID, row, state, event, details)
		})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}

func (a *App) applyRequestedStop(tx storage.Tx, itemID string, row storage.Execution, state State,
	event Event, details map[string]any) (storage.Execution, error) {
	updated, err := a.apply(tx, itemID, row, state, event, details, DecisionOptions{}, nil, nil)
	if err != nil {
		return updated, err
	}
	next, err := readState(updated.State)
	if err != nil || next.Stopping == nil || state.Status == Running {
		return updated, err
	}
	outstanding, err := tx.HasOutstandingWork(row.ID)
	if err != nil || outstanding {
		return updated, err
	}
	return a.apply(tx, itemID, updated, next, StopConfirmed, details, DecisionOptions{}, nil, nil)
}

func checkRepairRetirement(tx storage.Tx, itemID, executionID string, state State, event Event) error {
	if event != Cancel || present(state.PrimaryPR) || state.Stage == Publication || state.Stage == Delivery ||
		state.Stopping != nil || state.PendingOutput != nil {
		return &Conflict{"Repair retirement requires cancellation before any possible publication or finalization"}
	}
	published, err := tx.AttemptStageExists(executionID, string(Publication))
	if err != nil {
		return err
	}
	if published {
		return &Conflict{"Repair retirement cannot cancel work with a prior publication attempt"}
	}
	outstanding, err := tx.HasOutstandingWork(executionID)
	if err != nil {
		return err
	}
	if outstanding || state.Status == Running {
		return &Conflict{"Repair retirement cannot cancel work with an active reservation or attempt"}
	}
	for cursor := ""; ; {
		dependents, err := tx.DependentItems(itemID, cursor, refreshBatchSize)
		if err != nil {
			return err
		}
		for _, dependentID := range dependents {
			current, err := tx.CurrentExecution(dependentID)
			if err != nil {
				return err
			}
			dependent, err := readState(current.State)
			if err != nil {
				return err
			}
			if !Terminal(dependent.Status) {
				return &Conflict{"Repair retirement would strand prerequisite for item " + dependentID + "; resolve its link first"}
			}
		}
		if len(dependents) < refreshBatchSize {
			break
		}
		cursor = dependents[len(dependents)-1]
	}
	return nil
}

func (a *App) RetryFinalization(ctx context.Context, itemID, executionID string, request contract.Versioned, actor string, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "retry-finalization:"+itemID+":"+executionID, key, request, func() (any, error) {
			row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
			if err != nil {
				return nil, err
			}
			retried, err := tx.RetryFinalization(executionID)
			if err != nil {
				return nil, err
			}
			if !retried {
				return nil, &Conflict{"Only stalled finalization can be manually retried"}
			}
			updated, err := a.apply(tx, itemID, row, state, Finalize, map[string]any{"owner_retry": true, "actor": actor},
				DecisionOptions{Wait: &Wait{"Store the final Markdown report", "scheduled finalization retry"}}, nil, nil)
			if err != nil {
				return nil, err
			}
			return updated, nil
		})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}

// WorkHold lets a Captain record or clear an owner-directed hold on attempt-free work before delivery.
func (a *App) WorkHold(ctx context.Context, itemID, executionID string, request contract.WorkHold, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "hold:"+itemID+":"+executionID, key, request, func() (any, error) {
			if _, err := requireActingCaptain(tx, request.CaptainID, "An ended Captain cannot hold work"); err != nil {
				return nil, err
			}
			if err := requireHandoffCaptain(tx, executionID, request.CaptainID, a.Clock()); err != nil {
				return nil, err
			}
			row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
			if err != nil {
				return nil, err
			}
			active, err := tx.OpenAttempt(executionID)
			if err != nil {
				return nil, err
			}
			if active != nil {
				return nil, &Conflict{"An open attempt is held by its writer with `work wait --attempt`"}
			}
			var wait *Wait
			if request.Wait != nil {
				if wait, err = newWait(request.Wait.Reason, request.Wait.Trigger); err != nil {
					return nil, err
				}
			}
			view, err := a.apply(tx, itemID, row, state, Hold, map[string]any{"captain_id": request.CaptainID, "wait": request.Wait},
				DecisionOptions{Wait: wait}, nil, nil)
			if err != nil {
				return nil, err
			}
			return view, releaseHeldBuilding(tx, view, nil)
		})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}

func (a *App) finishResponse(ctx context.Context, result any) (any, error) {
	var execution storage.Execution
	var receipt *receiptRef
	switch value := result.(type) {
	case EncodedResponse:
		if value.execution == nil {
			return result, nil
		}
		execution = *value.execution
		receipt = value.receipt
	case storage.Execution:
		execution = value
	case writerBinding:
		execution = value.Execution
	default:
		return nil, errors.New("Execution response is not an execution")
	}
	state, err := readState(execution.State)
	if err != nil {
		return nil, err
	}
	if state.PendingOutput == nil {
		return result, nil
	}
	if a.afterIntent != nil {
		a.afterIntent()
	}
	finished, response, err := a.finalize(ctx, execution.ID, receipt)
	if err != nil {
		var unknown *storage.UnknownCommit
		if storage.IsBusy(err) || storage.IsFailure(err) || errors.As(err, &unknown) {
			slog.Error("Finalization could not access the store; return committed pending intent and reconcile current state",
				"execution_id", execution.ID, "error", err)
			// Phase one is already committed. This is its explicit pending
			// snapshot, never a claimed final output or blind mutation replay.
			return result, nil
		}
		return nil, err
	}
	if finished == nil {
		return result, nil
	}
	if response != nil {
		return *response, nil
	}
	return finished, nil
}

func (a *App) FinalizeAttempt(ctx context.Context, executionID string) (*storage.Execution, error) {
	result, _, err := a.finalize(ctx, executionID, nil)
	return result, err
}

// finalize runs phase two. For a fresh keyed request it replaces the pending
// receipt in the same transaction, so the response returned now and every
// later replay are the same bytes.
func (a *App) finalize(ctx context.Context, executionID string, receipt *receiptRef) (*storage.Execution, *EncodedResponse, error) {
	var result *storage.Execution
	var response *EncodedResponse
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		response = nil
		result, err = a.finalizeIn(tx, executionID)
		if err != nil {
			return err
		}
		if receipt == nil || result == nil {
			return nil
		}
		encoded, err := encodeResponse(*result)
		if err != nil {
			return err
		}
		if err := tx.ReplaceReceiptResponse(receipt.scope, receipt.key, receipt.response, string(encoded.JSON)); err != nil {
			return err
		}
		response = &EncodedResponse{JSON: encoded.JSON}
		return nil
	})
	return result, response, err
}

func (a *App) finalizeIn(tx storage.Tx, executionID string) (*storage.Execution, error) {
	var result *storage.Execution
	err := func() error {
		itemID, err := tx.ExecutionItem(executionID)
		if err == storage.ErrNotFound {
			return nil
		}
		if err != nil {
			return err
		}
		row, err := tx.Execution(itemID, executionID)
		if err != nil {
			return err
		}
		result = &row
		// Job due times use wall time, independently of
		// lifecycle timestamp/ID injection in disposable adapters.
		now := a.Clock().Unix()
		job, err := tx.DueFinalization(executionID, now)
		if err == storage.ErrNotFound {
			return nil
		}
		if err != nil {
			return err
		}
		state, err := readState(row.State)
		if err != nil {
			return err
		}
		err = tx.FinalizationSavepoint(func() error {
			updated, err := a.finish(tx, itemID, row, state, job)
			if err == nil {
				result = &updated
			}
			return err
		})
		if err != nil {
			var failure *storage.FinalizationFailure
			if !errors.As(err, &failure) {
				return err
			}
			reason, recognized := storage.FailureName(failure.Cause)
			var missing *Missing
			var conflict *Conflict
			if errors.As(failure.Cause, &missing) || errors.As(failure.Cause, &conflict) {
				reason, recognized = failure.Cause.Error(), true
			}
			if !recognized {
				return err
			}
			failures := job.Failures + 1
			var due *int64
			wait := &Wait{
				fmt.Sprintf("Final report storage stalled after %d failures (%s). Check database access and report integrity, then retry finalization.", failures, reason),
				"owner retry finalization",
			}
			if failures <= 4 {
				value := now + int64(1<<failures)
				due = &value
				wait = &Wait{"Final report storage failed (" + reason + "). Retrying automatically.", "scheduled finalization retry"}
			}
			if err := tx.RecordFinalizationFailure(row.ID, failures, due); err != nil {
				return err
			}
			updated, err := a.apply(tx, itemID, row, state, Finalize,
				map[string]any{"failure": reason, "failures": failures, "retry_at_unix": due},
				DecisionOptions{Wait: wait}, nil, nil)
			if err != nil {
				return err
			}
			result = &updated
		}
		return nil
	}()
	return result, err
}

func (a *App) DueMaintenanceFinalizations(ctx context.Context) ([]string, error) {
	var due []string
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		due, err = tx.DueFinalizations(a.Clock().Unix(), 32)
		return err
	})
	return due, err
}

func (a *App) ProcessFinalizations(ctx context.Context) error {
	due, err := a.DueMaintenanceFinalizations(ctx)
	if err != nil {
		return err
	}
	var failures []error
	for _, executionID := range due {
		if _, err := a.FinalizeAttempt(ctx, executionID); err != nil {
			failures = append(failures, err)
		}
	}
	return errors.Join(failures...)
}

func (a *App) finish(tx storage.Tx, itemID string, row storage.Execution, state State, job storage.FinalizationJob) (storage.Execution, error) {
	var markdown string
	var revision *string
	if state.PendingOutput == nil {
		return storage.Execution{}, &Conflict{"Only finalization may resume this execution"}
	}
	if *state.PendingOutput == Completed {
		revision = state.ReportDraft
		if revision == nil {
			return storage.Execution{}, &Missing{"Report draft not found"}
		}
		var err error
		markdown, err = tx.Draft(row.ID, *revision)
		if err == storage.ErrNotFound {
			return storage.Execution{}, &Missing{"Report draft not found"}
		}
		if err != nil {
			return storage.Execution{}, err
		}
		if contract.Digest(markdown) != *revision {
			return storage.Execution{}, &Conflict{"Reviewed report draft does not match its revision"}
		}
	} else {
		detailsJSON, err := tx.HistoryDetails(row.ID, job.IntentVersion)
		if err != nil {
			return storage.Execution{}, err
		}
		var details struct {
			Reason string `json:"reason"`
		}
		if err := json.Unmarshal([]byte(detailsJSON), &details); err != nil {
			return storage.Execution{}, err
		}
		attempted, err := tx.AttemptCounts(row.ID)
		if err != nil {
			return storage.Execution{}, err
		}
		title := "Failure"
		if *state.PendingOutput == Cancelled {
			title = "Cancellation"
		}
		recorded := func(value *string) string {
			if !present(value) {
				return "None recorded"
			}
			return *value
		}
		markdown = fmt.Sprintf("# %s report\n\nLast stage: %s\n\nReason: %s\n\nStages attempted (attempt counts): %s\n\n"+
			"Partial PR: %s\n\nCandidate: %s\n\nReport draft revision: %s\n\n"+
			"Next action: Review the execution timeline and any partial artifacts. "+
			"Resolve the reason for stopping before rerunning the item.\n",
			title, state.Stage, details.Reason, attempted, recorded(state.PrimaryPR), recorded(state.Candidate), recorded(state.ReportDraft))
	}
	existing, err := tx.Report(row.ID)
	if err == storage.ErrNotFound {
		if err := tx.InsertReport(row.ID, markdown); err != nil {
			return storage.Execution{}, err
		}
	} else if err != nil {
		return storage.Execution{}, err
	} else if existing != markdown {
		return storage.Execution{}, &Conflict{"Existing report differs from the intended final Markdown"}
	}
	output := &StoredReport{Reference: "/v1/items/" + itemID + "/executions/" + row.ID + "/report", DraftRevision: revision}
	updated, err := a.apply(tx, itemID, row, state, Finalize, map[string]any{"report": output.Reference},
		DecisionOptions{Evidence: Evidence{StoredReport: output}}, nil, nil)
	if err != nil {
		return storage.Execution{}, err
	}
	next, err := readState(updated.State)
	if err != nil {
		return storage.Execution{}, err
	}
	if Terminal(next.Status) {
		if err := tx.EndWriters(row.ID, executionEndReason(next.Status), timestamp(a.Clock())); err != nil {
			return storage.Execution{}, err
		}
	}
	if err := tx.DeleteFinalization(row.ID); err != nil {
		return storage.Execution{}, err
	}
	return updated, nil
}
