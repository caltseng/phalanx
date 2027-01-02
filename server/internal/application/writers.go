package application

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func needsBuilding(stage Stage) bool { return stage != Publication && stage != Delivery }

const buildingReservationTTL = 2 * time.Minute

const expiredBuildingRequest = "Building request expired; retry to rejoin the queue"

type admissionContext struct {
	Capacity storage.DispatchSettings
	Cutoff   string
}

func admissionSnapshot(tx storage.Tx, capacity *storage.DispatchSettings, now time.Time) (admissionContext, error) {
	if capacity == nil {
		settings, err := tx.DispatchSettings(timestamp(now))
		if err != nil {
			return admissionContext{}, err
		}
		capacity = &settings
	}
	snapshot := admissionContext{*capacity, timestamp(now.Add(-buildingReservationTTL))}
	free := capacity.MaxBuildingWriters - capacity.BuildingWriters
	if capacity.Paused {
		free = 0
	}
	reservations, err := tx.BuildingReservations(now.UnixMilli(), snapshot.Cutoff, free)
	if err != nil {
		return admissionContext{}, err
	}
	for i := range reservations {
		requested, err := time.Parse(time.RFC3339Nano, reservations[i].RequestedAt)
		if err != nil {
			return admissionContext{}, err
		}
		reservations[i].AgeSeconds = max(0, int64(now.Sub(requested)/time.Second))
	}
	snapshot.Capacity.BuildingReservations = reservations
	return snapshot, nil
}

func writerRecord(tx storage.Tx, id string) (storage.WriterRecord, error) {
	writer, err := tx.WriterRecord(id)
	if err == storage.ErrNotFound {
		return writer, &Missing{"Writer not found"}
	}
	return writer, err
}

func buildingReason(capacity storage.DispatchSettings, writerID string) *string {
	reason := ""
	if capacity.Paused {
		reason = "Dispatch is paused"
	} else if capacity.BuildingWriters >= capacity.MaxBuildingWriters {
		reason = fmt.Sprintf("Building capacity exhausted: %d/%d", capacity.BuildingWriters, capacity.MaxBuildingWriters)
	} else if capacity.MaxBuildingWriters-capacity.BuildingWriters <= int64(len(capacity.BuildingReservations)) {
		for _, reservation := range capacity.BuildingReservations {
			if reservation.WriterID == writerID {
				return nil
			}
		}
		reason = fmt.Sprintf("Building capacity reserved for waiting PR rework writers (%d slots)", len(capacity.BuildingReservations))
	}
	if reason == "" {
		return nil
	}
	return &reason
}

func buildingRequestBlocked(capacity storage.DispatchSettings, writerID string, building bool, requestedAt *string) bool {
	return present(requestedAt) && !building && buildingReason(capacity, writerID) != nil
}

func admissionReason(capacity storage.DispatchSettings, stage Stage) *string {
	var reason string
	if capacity.Paused {
		reason = "Dispatch is paused"
	} else if capacity.ActiveWriters >= capacity.MaxWriters {
		reason = fmt.Sprintf("Total capacity exhausted: max_writers=%d", capacity.MaxWriters)
	} else if needsBuilding(stage) {
		return buildingReason(capacity, "")
	}
	if reason == "" {
		return nil
	}
	return &reason
}

func (current admissionContext) buildingWait(requestedAt, writerID string) string {
	if requestedAt <= current.Cutoff {
		return expiredBuildingRequest
	}
	if reason := buildingReason(current.Capacity, writerID); reason != nil {
		return *reason
	}
	return "Building capacity available; retry acquisition"
}

type writerView struct {
	ID                  string  `json:"id"`
	CaptainID           string  `json:"captain_id"`
	Runtime             string  `json:"runtime"`
	Nonce               string  `json:"nonce"`
	State               string  `json:"state"`
	AttemptID           *string `json:"attempt_id"`
	ReplacedID          *string `json:"replaced_id"`
	SessionID           *string `json:"session_id"`
	SessionURL          *string `json:"session_url"`
	CreatedAt           string  `json:"created_at"`
	ConfirmedAt         *string `json:"confirmed_at"`
	AbandonedAt         *string `json:"abandoned_at"`
	StateReportedAt     *string `json:"state_reported_at"`
	LastProgressAt      *string `json:"last_progress_at"`
	ProgressNote        *string `json:"progress_note"`
	EndedAt             *string `json:"ended_at"`
	EndReason           *string `json:"end_reason"`
	Building            bool    `json:"building"`
	BuildingRequestedAt *string `json:"building_requested_at"`
	CapacityRevision    int64   `json:"capacity_revision"`
	HandoffHead         *string `json:"handoff_head"`
	CapacityWait        *string `json:"capacity_wait"`
	CapacityNotice      string  `json:"capacity_notice,omitempty"`
}

type writerBinding struct {
	storage.Execution
	ItemID                     string               `json:"item_id"`
	ContextLinks               any                  `json:"context_links"`
	SourceIssue                any                  `json:"source_issue,omitempty"`
	LastReply                  *storage.Reply       `json:"last_reply"`
	Usage                      *storage.LatestUsage `json:"usage"`
	Writer                     writerView           `json:"writer"`
	IndependentFinalHeadReview bool                 `json:"independent_final_head_review"`
}

func (a *App) bindingWithContext(tx storage.Tx, writer storage.WriterRecord, current *admissionContext) (writerBinding, error) {
	execution, err := tx.Execution(writer.ItemID, writer.ExecutionID)
	if err != nil {
		return writerBinding{}, err
	}
	_, request, err := requestObject(tx, writer.ItemID)
	if err != nil {
		return writerBinding{}, err
	}
	contextLinks, exists := request["context_links"]
	if !exists {
		contextLinks = []string{}
	}
	reply, err := tx.LatestReply(execution.ID)
	if err != nil {
		return writerBinding{}, err
	}
	usage, err := tx.LatestUsage(writer.ID)
	if err != nil {
		return writerBinding{}, err
	}
	handoff, err := tx.Handoff(execution.ID)
	if err != nil {
		return writerBinding{}, err
	}
	required, err := tx.IndependentReviewRequired(execution.ID)
	if err != nil {
		return writerBinding{}, err
	}
	var capacityWait *string
	if present(writer.BuildingRequestedAt) && !writer.Building {
		if current == nil {
			snapshot, err := admissionSnapshot(tx, nil, a.Clock())
			if err != nil {
				return writerBinding{}, err
			}
			current = &snapshot
		}
		reason := current.buildingWait(*writer.BuildingRequestedAt, writer.ID)
		capacityWait = &reason
	}
	state := writer.State
	if present(writer.EndedAt) {
		state = "ended"
	}
	return writerBinding{
		Execution: execution, ItemID: writer.ItemID, ContextLinks: contextLinks, SourceIssue: request["source_issue"], LastReply: reply, Usage: usage,
		IndependentFinalHeadReview: required,
		Writer: writerView{
			ID: writer.ID, CaptainID: writer.CaptainID, Runtime: writer.Runtime, Nonce: writer.Nonce,
			State: state, AttemptID: writer.AttemptID, ReplacedID: writer.ReplacedID,
			SessionID: writer.SessionID, SessionURL: writer.SessionURL, CreatedAt: writer.CreatedAt,
			ConfirmedAt: writer.ConfirmedAt, AbandonedAt: writer.AbandonedAt, StateReportedAt: writer.StateReportedAt,
			LastProgressAt: writer.LastProgressAt, ProgressNote: writer.ProgressNote,
			EndedAt: writer.EndedAt, EndReason: writer.EndReason,
			Building: writer.Building, BuildingRequestedAt: writer.BuildingRequestedAt,
			CapacityRevision: writer.CapacityRevision, HandoffHead: handoff, CapacityWait: capacityWait,
		},
	}, nil
}

func (a *App) acquireBuilding(tx storage.Tx, writer storage.WriterRecord, capacity *storage.DispatchSettings, now time.Time) (bool, *admissionContext, error) {
	if writer.Building {
		return true, nil, nil
	}
	if writer.BuildingRequestedAt == nil || *writer.BuildingRequestedAt <= timestamp(now.Add(-buildingReservationTTL)) {
		if err := tx.RequestBuilding(writer.ID, timestamp(now)); err != nil {
			return false, nil, err
		}
	}
	current, err := admissionSnapshot(tx, capacity, now)
	if err != nil {
		return false, nil, err
	}
	if buildingReason(current.Capacity, writer.ID) != nil {
		return false, &current, nil
	}
	if err := tx.GrantBuilding(writer.ID); err != nil {
		return false, nil, err
	}
	return true, nil, nil
}

func (a *App) claimNext(tx storage.Tx, writer storage.WriterRecord, continuedFrom *string, capacity *storage.DispatchSettings) (*admissionContext, error) {
	var current *admissionContext
	row, err := tx.Execution(writer.ItemID, writer.ExecutionID)
	if err != nil {
		return nil, err
	}
	state, err := readState(row.State)
	if err != nil {
		return nil, err
	}
	var attemptID *string
	nowMS := a.Clock().UnixMilli()
	if state.Status == Queued && state.Stopping == nil && state.PendingOutput == nil &&
		row.ReadySince != nil && *row.ReadySince <= nowMS {
		if capacity == nil {
			settings, err := tx.DispatchSettings(timestamp(a.Clock()))
			if err != nil {
				return nil, err
			}
			capacity = &settings
		}
		acquired := true
		if needsBuilding(state.Stage) {
			acquired, current, err = a.acquireBuilding(tx, writer, capacity, a.Clock())
			if err != nil {
				return nil, err
			}
		}
		if acquired && !capacity.Paused {
			pins, unmet, err := resolveDependencies(tx, writer.ItemID)
			if err != nil {
				return nil, err
			}
			if len(unmet) != 0 {
				if err := refreshWait(tx, writer.ItemID, writer.ExecutionID, nowMS); err != nil {
					return nil, err
				}
			} else {
				id, err := a.ID()
				if err != nil {
					return nil, err
				}
				if err := tx.InsertAttempt(id, row.ID, string(state.Stage), timestamp(a.Clock())); err != nil {
					return nil, err
				}
				details := map[string]any{"writer_id": writer.ID, "ready_since_ms": row.ReadySince, "dependencies": pins}
				if continuedFrom != nil {
					details["continued_from"] = *continuedFrom
				}
				if _, err := a.apply(tx, writer.ItemID, row, state, Claim, details, DecisionOptions{}, &id, nil); err != nil {
					return nil, err
				}
				attemptID = &id
			}
		}
	}
	return current, tx.SetWriterAttempt(writer.ID, attemptID)
}

func requireActingCaptain(tx storage.Tx, captainID, message string) (storage.Captain, error) {
	captain, err := tx.Captain(captainID)
	if err == storage.ErrNotFound {
		return captain, &Missing{"Captain not found"}
	}
	if err != nil {
		return captain, err
	}
	if captain.State == "ended" {
		return captain, &Conflict{message}
	}
	return captain, nil
}

func (a *App) confirmStopped(tx storage.Tx, row storage.Execution, state State, attemptID *string, details map[string]any) error {
	if state.Stopping == nil || (*state.Stopping != Cancelled && *state.Stopping != Failed) {
		return &Conflict{"No stop request is awaiting worker confirmation"}
	}
	original, err := tx.StopIntentDetails(row.ID)
	if err != nil {
		return err
	}
	value, _, err := contract.Decode([]byte(original))
	if err != nil {
		return err
	}
	stored, ok := contract.ObjectValues(value)
	if !ok {
		return errors.New("Stop intent details are not an object")
	}
	for key, value := range stored {
		details[key] = value
	}
	itemID, err := tx.ExecutionItem(row.ID)
	if err != nil {
		return err
	}
	_, err = a.apply(tx, itemID, row, state, StopConfirmed, details, DecisionOptions{}, attemptID, nil)
	return err
}

// releaseWriter ends a writer whose session is stopped. Its open attempt is
// requeued at the same stage: as a counted retry, or with exhaustion details as
// an uncounted provider-exhaustion requeue.
func (a *App) releaseWriter(tx storage.Tx, writer storage.WriterRecord, reason string, exhaustion map[string]any) error {
	row, err := tx.Execution(writer.ItemID, writer.ExecutionID)
	if err != nil {
		return err
	}
	state, err := readState(row.State)
	if err != nil {
		return err
	}
	if state.Stage == Delivery && state.ReadyRevision != nil &&
		!Terminal(state.Status) && state.Stopping == nil && state.PendingOutput == nil {
		superseded, err := readinessSuperseded(tx, row.ID, state.ReadyRevision.Head)
		if err != nil {
			return err
		}
		if superseded {
			if err := a.revokeReadiness(tx, writer.ItemID, row, state); err != nil {
				return err
			}
			row, err = tx.Execution(writer.ItemID, writer.ExecutionID)
			if err != nil {
				return err
			}
			state.ReadyRevision = nil
		}
	}
	attempt, err := tx.OpenAttempt(row.ID)
	if err != nil {
		return err
	}
	details := map[string]any{"reason": "Writer released: " + reason, "writer_id": writer.ID}
	if state.Stopping != nil && (attempt == nil || sameText(attempt, writer.AttemptID)) {
		if err := a.confirmStopped(tx, row, state, attempt, details); err != nil {
			return err
		}
	} else if attempt != nil && sameText(attempt, writer.AttemptID) {
		event := Retry
		if exhaustion != nil {
			event = Exhausted
			for key, value := range exhaustion {
				details[key] = value
			}
		}
		if _, err := a.apply(tx, writer.ItemID, row, state, event, details,
			DecisionOptions{RetryAllowed: true}, attempt, nil); err != nil {
			return err
		}
	}
	if err := tx.RelinquishBuilding(writer.ID); err != nil {
		return err
	}
	if err := tx.SetHandoff(writer.ExecutionID, nil); err != nil {
		return err
	}
	return tx.EndWriter(writer.ID, timestamp(a.Clock()), reason)
}

func (a *App) RegisterWriter(ctx context.Context, itemID, executionID string, request contract.WriterRegistration) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		old, err := tx.WriterByNonce(request.Nonce)
		if err != nil {
			return err
		}
		if old != nil {
			if old.ItemID != itemID || old.ExecutionID != executionID || old.CaptainID != request.CaptainID ||
				old.Runtime != request.Runtime || old.TokenDigest != request.TokenDigest ||
				(old.ReplacedID == nil) != (request.Replaces == nil) ||
				(old.ReplacedID != nil && *old.ReplacedID != *request.Replaces) {
				return &Conflict{"This nonce was already used for a different registration"}
			}
			if request.ReviewCharterRevision != nil && old.EndedAt == nil {
				row, err := tx.Execution(itemID, executionID)
				if err != nil {
					return err
				}
				if err := requireIndependentReview(tx, row, timestamp(a.Clock()), map[string]any{
					"captain_id": request.CaptainID, "charter_revision": *request.ReviewCharterRevision,
				}); err != nil {
					return err
				}
			}
			result, err = a.bindingWithContext(tx, *old, nil)
			return err
		}
		captain, err := requireActingCaptain(tx, request.CaptainID, "An ended Captain cannot act on writers")
		if err != nil {
			return err
		}
		if err := requireHandoffCaptain(tx, executionID, request.CaptainID, a.Clock()); err != nil {
			return err
		}
		if err := requireOffTrial(tx, captain, a.Clock()); err != nil {
			return err
		}
		admission, err := admissionSnapshot(tx, nil, a.Clock())
		if err != nil {
			return err
		}
		if admission.Capacity.Paused {
			return &Conflict{"Dispatch is paused. No new writers are registered until it resumes"}
		}
		pickup, err := captainPickup(captain)
		if err != nil {
			return err
		}
		if pickup.WorkspaceReadOnly {
			return &Conflict{readOnlyPickup}
		}
		if pickup.LaunchBlocker != nil {
			return &Conflict{*pickup.LaunchBlocker}
		}
		pause := findPause(admission.Capacity.PausedScopes, request.Runtime, pickup.account, true)
		if pause == nil {
			pause = findPause(admission.Capacity.PausedScopes, pickup.runtime, pickup.account, true)
		}
		if pause != nil {
			return &Conflict{describePause(*pause) + ". No new writers are registered in this scope until the owner " +
				"resumes it; a Captain in an unpaused scope may take the item"}
		}
		_, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
		if err != nil {
			return err
		}
		if monitoringQuarantine(state) {
			return &Conflict{"Quarantine soak is monitoring without a writer"}
		}
		current, err := tx.OpenWriterRecord(executionID)
		if err != nil {
			return err
		}
		if Terminal(state.Status) || state.Stopping != nil || state.PendingOutput != nil {
			if current != nil && state.Stopping != nil {
				return &Conflict{"The execution is closing. Withdraw writer " + current.ID + " with stopped=true to confirm the stop"}
			}
			return &Conflict{"The execution is closed or closing"}
		}
		if current != nil {
			if request.Replaces == nil || *request.Replaces != current.ID {
				return &Conflict{"Execution already has writer " + current.ID + ". Name it in replaces to replace it"}
			}
			if !request.ReplacedStopped {
				return &Conflict{"Replacing a writer requires attesting that its session is stopped"}
			}
			if err := requireInheritedStop(tx, *current, request.CaptainID); err != nil {
				return err
			}
			if err := a.releaseWriter(tx, *current, "replaced", nil); err != nil {
				return err
			}
		} else if request.Replaces != nil {
			return &Conflict{"The writer to replace is no longer registered"}
		}
		if current == nil {
			wait := admissionReason(admission.Capacity, state.Stage)
			if wait != nil {
				active, err := tx.ActiveWriters()
				if err != nil {
					return err
				}
				names := []string{}
				for _, row := range active {
					session := "unconfirmed"
					if present(row.SessionID) {
						session = *row.SessionID
					}
					names = append(names, row.ID+" (item "+row.ItemID+", session "+session+")")
				}
				return &Conflict{"Wait: dispatch " + *wait + "; active writers: " + strings.Join(names, ", ") +
					". Retry when a writer ends; no escalation needed"}
			}
		}
		row, err := tx.Execution(itemID, executionID)
		if err != nil {
			return err
		}
		state, err = readState(row.State)
		if err != nil {
			return err
		}
		if state.Status == Running {
			return &Conflict{"An active attempt holds this execution"}
		}
		id, err := a.ID()
		if err != nil {
			return err
		}
		writer := storage.WriterRecord{ID: id, ExecutionID: executionID, ItemID: itemID, CaptainID: request.CaptainID,
			Runtime: request.Runtime, Nonce: request.Nonce, TokenDigest: request.TokenDigest, ReplacedID: request.Replaces,
			CreatedAt: timestamp(a.Clock()), Building: needsBuilding(state.Stage)}
		if current != nil {
			writer.Building, writer.BuildingRequestedAt = current.Building, current.BuildingRequestedAt
		}
		if err := tx.InsertWriter(writer); err != nil {
			return err
		}
		if request.ReviewCharterRevision != nil && state.Target != ReportTarget {
			if err := requireIndependentReview(tx, row, timestamp(a.Clock()), map[string]any{
				"captain_id": request.CaptainID, "charter_revision": *request.ReviewCharterRevision,
			}); err != nil {
				return err
			}
		}
		writer, err = writerRecord(tx, id)
		if err != nil {
			return err
		}
		// Replacement preserves both capacity allocations; only the rework ordering needs refreshing.
		snapshot, err := a.claimNext(tx, writer, nil, &admission.Capacity)
		if err != nil {
			return err
		}
		writer, err = writerRecord(tx, id)
		if err != nil {
			return err
		}
		result, err = a.bindingWithContext(tx, writer, snapshot)
		return err
	})
	return result, err
}

func (a *App) WriterCapacity(ctx context.Context, writerID string, request contract.WriterCapacity) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		if writer.EndedAt != nil {
			return &Conflict{"The writer has ended"}
		}
		if strconv.FormatInt(writer.CapacityRevision, 10) != string(request.ExpectedRevision) {
			return &Conflict{"Writer capacity changed; read status before retrying"}
		}
		execution, err := tx.Execution(writer.ItemID, writer.ExecutionID)
		if err != nil {
			return err
		}
		state, err := readState(execution.State)
		if err != nil {
			return err
		}
		if Terminal(state.Status) || state.Stopping != nil || state.PendingOutput != nil {
			return &Conflict{"The execution is closed or closing"}
		}
		var snapshot *admissionContext
		var capacityNotice string
		if request.Phase == "delivering" {
			if needsBuilding(state.Stage) {
				return &Conflict{"Development, self-review and report work must retain Building capacity"}
			}
			if writer.Building {
				if request.HandoffHead == nil {
					return &Conflict{"Returning to delivery requires the reviewed commit's handoff_head"}
				}
				if err := tx.SetHandoff(execution.ID, request.HandoffHead); err != nil {
					return err
				}
			} else if writer.BuildingRequestedAt != nil {
				if err := a.revokeReadiness(tx, writer.ItemID, execution, state); err != nil {
					return err
				}
			}
			if err := tx.RelinquishBuilding(writerID); err != nil {
				return err
			}
			// Before the revocation transition, rework could leave the reviewed head in state.
			if writer.Building && state.ReadyRevision != nil && *request.HandoffHead == state.ReadyRevision.Head {
				if err := refreshDependents(tx, writer.ItemID, "", a.Clock()); err != nil {
					return err
				}
			}
		} else {
			now := a.Clock()
			dependencyWait, err := tx.DependencyWaitPresent(execution.ID)
			if err != nil {
				return err
			}
			if state.Status == WaitingForInput || WorkHeld(state) || dependencyWait ||
				(execution.RetryAt != nil && *execution.RetryAt > now.UnixMilli()) ||
				(state.Status == Queued && (execution.ReadySince == nil || *execution.ReadySince > now.UnixMilli())) {
				return &Conflict{"Resolve input, holds, dependencies or scheduling wait before starting building work"}
			}
			if present(writer.BuildingRequestedAt) && *writer.BuildingRequestedAt <= timestamp(now.Add(-buildingReservationTTL)) {
				capacityNotice = "Previous Building request expired; retried as a new request"
			}
			_, snapshot, err = a.acquireBuilding(tx, writer, nil, now)
			if err != nil {
				return err
			}
			if err := a.revokeReadiness(tx, writer.ItemID, execution, state); err != nil {
				return err
			}
		}
		writer, err = writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		binding, err := a.bindingWithContext(tx, writer, snapshot)
		binding.Writer.CapacityNotice = capacityNotice
		result = binding
		return err
	})
	return result, err
}

func (a *App) WriterNext(ctx context.Context, writerID string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		if writer.EndedAt != nil {
			return &Conflict{"The writer has ended"}
		}
		active := false
		if writer.AttemptID != nil {
			active, err = tx.AttemptActive(*writer.AttemptID)
			if err != nil {
				return err
			}
		}
		var snapshot *admissionContext
		if !active {
			snapshot, err = a.claimNext(tx, writer, nil, nil)
			if err != nil {
				return err
			}
		}
		writer, err = writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		result, err = a.bindingWithContext(tx, writer, snapshot)
		return err
	})
	return result, err
}

func (a *App) WriterProgress(ctx context.Context, writerID string, request contract.WriterProgress) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if err := tx.Progress(writerID, timestamp(a.Clock()), request.Note); err != nil {
			return err
		}
		writer, err := writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		result, err = a.bindingWithContext(tx, writer, nil)
		return err
	})
	return result, err
}

func boundWriter(tx storage.Tx, itemID, executionID, writerID string) (storage.WriterRecord, error) {
	writer, err := writerRecord(tx, writerID)
	if err != nil {
		return writer, err
	}
	if writer.ItemID != itemID || writer.ExecutionID != executionID {
		return writer, &Missing{"Writer not found"}
	}
	return writer, nil
}

func (a *App) authorizeWriter(tx storage.Tx, writer storage.WriterRecord, captainID string) (string, error) {
	if _, err := requireActingCaptain(tx, captainID, "An ended Captain cannot act on writers"); err != nil {
		return "", err
	}
	if err := requireHandoffCaptain(tx, writer.ExecutionID, captainID, a.Clock()); err != nil {
		return "", err
	}
	if writer.CaptainID == captainID || writer.ConfirmedAt != nil {
		return writer.CaptainID, nil
	}
	owner, err := tx.Captain(writer.CaptainID)
	if err == storage.ErrNotFound {
		return "", &Missing{"Captain not found"}
	}
	if err != nil {
		return "", err
	}
	if writer.AbandonedAt == nil && owner.State != "ended" {
		gone, err := captainGone(owner)
		if err != nil {
			return "", err
		}
		if a.Clock().Before(gone) {
			return "", &Conflict{"Captain " + owner.ID + " owns this unconfirmed intent"}
		}
	}
	return captainID, nil
}

// requireInheritedStop keeps a writer that came with an owner handoff until its stop is on record.
// Launch clients attest every replacement, and its new Captain may be unable to see that session.
// The Captain that launched the writer attests its own session as usual.
func requireInheritedStop(tx storage.Tx, writer storage.WriterRecord, captainID string) error {
	handoff, err := currentHandoff(tx, writer.ExecutionID)
	if err != nil || handoff == nil || !sameText(handoff.WriterID, &writer.ID) ||
		sameText(handoff.SourceCaptainID, &captainID) || writer.State == "stopped" {
		return err
	}
	return &Conflict{"Writer " + writer.ID + " was handed over while " + writer.State +
		". Keep it, or stop its session and report state stopped before ending or replacing it"}
}

func (a *App) UpdateWriter(ctx context.Context, itemID, executionID string, request contract.WriterUpdate) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := boundWriter(tx, itemID, executionID, request.WriterID)
		if err != nil {
			return err
		}
		if writer.EndedAt != nil {
			return &Conflict{"The writer has ended"}
		}
		// The Captain that handed this writer over may be the only one that can see its session, so it
		// still reports the session's identity and state, even after its shift ended. The writer stays
		// with its new Captain.
		handoff, err := currentHandoff(tx, executionID)
		if err != nil {
			return err
		}
		owner := writer.CaptainID
		if handoff == nil || !sameText(handoff.WriterID, &writer.ID) || !sameText(handoff.SourceCaptainID, &request.CaptainID) {
			if owner, err = a.authorizeWriter(tx, writer, request.CaptainID); err != nil {
				return err
			}
		}
		if request.Abandon && request.CaptainID != writer.CaptainID {
			return &Conflict{"Only the owning Captain abandons its intent"}
		}
		if request.SessionID == nil && request.SessionURL != nil && writer.SessionID == nil {
			return &Conflict{"Confirm the native session ID with its link"}
		}
		if request.SessionID != nil && writer.SessionID != nil && *writer.SessionID != *request.SessionID {
			return &Conflict{"The writer is already confirmed with another native session"}
		}
		confirming := request.SessionID != nil && writer.SessionID == nil
		state := writer.State
		if request.State != nil {
			state = *request.State
		} else if confirming {
			state = "busy"
		}
		if err := tx.ConfirmWriter(writer.ID, owner, state, timestamp(a.Clock()), request.SessionID, request.SessionURL,
			confirming, request.Abandon, request.State != nil); err != nil {
			return err
		}
		writer, err = writerRecord(tx, writer.ID)
		if err != nil {
			return err
		}
		result, err = a.bindingWithContext(tx, writer, nil)
		return err
	})
	return result, err
}

func (a *App) WithdrawWriter(ctx context.Context, itemID, executionID string, request contract.WriterWithdrawal) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, err := boundWriter(tx, itemID, executionID, request.WriterID)
		if err != nil {
			return err
		}
		if writer.EndedAt == nil {
			if _, err := a.authorizeWriter(tx, writer, request.CaptainID); err != nil {
				return err
			}
			if writer.ConfirmedAt != nil && !request.Stopped {
				return &Conflict{"Withdrawing a confirmed writer requires attesting that its session is stopped"}
			}
			if err := requireInheritedStop(tx, writer, request.CaptainID); err != nil {
				return err
			}
			reason := "withdrawn by Captain " + request.CaptainID + ": " + request.Reason
			if request.Exhaustion != nil {
				err = a.exhaustWriter(tx, writer, *request.Exhaustion, "Captain "+request.CaptainID, reason)
			} else {
				err = a.releaseWriter(tx, writer, reason, nil)
			}
			if err != nil {
				return err
			}
			writer, err = writerRecord(tx, writer.ID)
			if err != nil {
				return err
			}
		}
		result, err = a.bindingWithContext(tx, writer, nil)
		return err
	})
	return result, err
}
