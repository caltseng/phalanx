package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"
	"unicode"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	captainHeartbeatTimeout      = 15 * time.Minute
	captainActivityFloor         = time.Minute
	captainWakeGrace             = 10 * time.Minute
	captainHandoffGrace          = 30 * time.Minute
	captainReinforcementInterval = 90 * time.Minute
)

func captainRow(tx storage.Tx, id string) (storage.Captain, error) {
	row, err := tx.Captain(id)
	if err == storage.ErrNotFound {
		return row, &Missing{"Captain not found"}
	}
	if err == nil && row.RegistryRemovalJSON != nil {
		return row, &Missing{"Captain registration removed"}
	}
	return row, err
}

func (a *App) RemoveCaptain(ctx context.Context, id string, request contract.CaptainRemoval) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := tx.Captain(id)
		if err == storage.ErrNotFound {
			return &Missing{"Captain not found"}
		}
		if err != nil {
			return err
		}
		if row.RegistryRemovalJSON != nil {
			result, _, err = contract.Decode([]byte(*row.RegistryRemovalJSON))
			return err
		}
		if row.State != "ended" {
			return &Conflict{"End the Captain registration before removal; stale heartbeat is not native-session evidence"}
		}
		now := a.Clock().UTC()
		if err := verifyNativeEvidence(row, request.SessionRef, request.Runtime, request.SessionID,
			request.ExpectedHeartbeatAt, request.Outcome, request.ObservedAt.Time, now); err != nil {
			return err
		}
		open, err := tx.CaptainHasOpenWriters(id)
		if err != nil {
			return err
		}
		if open {
			return &Conflict{"Captain still owns open writers or launch intents; resolve ownership without revoking work before removal"}
		}
		result = map[string]any{"captain_id": id, "removed_at": timestamp(now), "removed_by": "owner",
			"verification": request, "history_retained": true}
		receipt, err := contract.Canonical(result)
		if err != nil {
			return err
		}
		evidence, err := contract.Canonical(request)
		if err != nil {
			return err
		}
		return tx.SaveReceipt("captain-removal", id, contract.Digest(evidence), receipt)
	})
	return result, err
}

// verifyNativeEvidence binds an owner or Captain native-session attestation to the exact
// registration snapshot. The API records the attestation; it never calls native runtimes.
func verifyNativeEvidence(row storage.Captain, sessionRef, runtime, sessionID, heartbeatAt, outcome string,
	observed, now time.Time) error {
	if row.HeartbeatAt != heartbeatAt || row.SessionRef != sessionRef {
		return &Conflict{"Captain registration changed; inspect it and verify its native session again"}
	}
	// Attestations must name the exact ID, not a normalized lookup key.
	identity := parseSessionReference(row.SessionRef)
	if identity.runtime == "" && nativeID.MatchString(identity.id) && outcome != "not_found" {
		// A positive native record lets the attester name a legacy bare ID's runtime.
		// Not-found evidence cannot establish which runtime owns an unbound ID.
		for _, known := range nativePrefixes {
			if runtime == known.runtime {
				identity.runtime = known.runtime
				break
			}
		}
	}
	if !identity.native() || identity != (sessionKey{runtime, sessionID}) {
		return &Conflict{"Native-session evidence requires the exact native session identity and matching runtime; " +
			"unresolved bindings must be retained"}
	}
	if observed.Sub(now) > time.Minute {
		return &Conflict{"Native-session verification is more than 60 seconds in the future"}
	}
	if now.Sub(observed) > 5*time.Minute {
		return &Conflict{"Native-session verification must be within the last five minutes"}
	}
	return nil
}

// RetireCaptain ends an abandoned registration that is no longer live, on recorded native-loss
// evidence. A live acting Captain takes over its open writers and launch intents; the owner may
// instead settle unconfirmed intents as abandoned. Live registrations are always refused.
func (a *App) RetireCaptain(ctx context.Context, id string, request contract.CaptainRetirement, owner bool) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := captainRow(tx, id)
		if err != nil {
			return err
		}
		if saved, err := tx.Receipt("captain-retirement", id); err == nil {
			result, _, err = contract.Decode([]byte(saved.Response))
			return err
		} else if err != storage.ErrNotFound {
			return err
		}
		if row.State == "ended" {
			return &Conflict{"The Captain registration has already ended; nothing to retire"}
		}
		now := a.Clock().UTC()
		gone, err := captainGone(row)
		if err != nil {
			return err
		}
		if now.Before(gone) {
			return &Conflict{"Captain " + id + " is live until " + timestamp(gone) +
				"; resume it or let it hand off. Only a stale, non-live registration can be retired"}
		}
		var actor *storage.Captain
		if request.CaptainID == nil {
			if !owner {
				return &Conflict{"Name the acting live Captain in captain_id; only the owner retires without one"}
			}
		} else {
			if *request.CaptainID == id {
				return &Conflict{"A Captain cannot retire its own registration; hand off instead"}
			}
			acting, err := captainRow(tx, *request.CaptainID)
			if err != nil {
				return err
			}
			_, live, err := liveSnapshot(tx, now)
			if err != nil {
				return err
			}
			if _, ok := live[acting.ID]; !ok || acting.State != "active" {
				return &Conflict{"The acting Captain must be a live, active registration"}
			}
			actor = &acting
		}
		if err := verifyNativeEvidence(row, request.SessionRef, request.Runtime, request.SessionID,
			request.ExpectedHeartbeatAt, request.Outcome, request.ObservedAt.Time, now); err != nil {
			return err
		}
		if request.Outcome == "inactive" {
			heartbeat, err := time.Parse(time.RFC3339Nano, row.HeartbeatAt)
			if err != nil {
				return err
			}
			if request.NativeLastActivityAt.Time.After(heartbeat) {
				return &Conflict{"The native session recorded activity after the registration's last heartbeat; " +
					"it may still be coordinating, so resume it instead of retiring it"}
			}
		}
		writers, err := tx.OpenCaptainWriters(id)
		if err != nil {
			return err
		}
		stamp, retiredBy := timestamp(now), "owner"
		abandoned, retained := []string{}, []string{}
		var transferredTo *string
		if actor != nil {
			retiredBy, transferredTo = actor.ID, &actor.ID
			if err := tx.TransferCaptainWriters(id, actor.ID); err != nil {
				return err
			}
		} else {
			for _, writer := range writers {
				if writer.Confirmed {
					// Any live Captain may already act on confirmed writers.
					retained = append(retained, writer.ID)
				} else if !writer.Abandoned {
					abandoned = append(abandoned, writer.ID)
				}
			}
			if err := tx.AbandonCaptainIntents(id, stamp); err != nil {
				return err
			}
		}
		note := firstRunes("Retired by "+retiredBy+" on native-loss evidence ("+request.Outcome+"): "+request.Evidence, 16000)
		if err := tx.EndCaptain(id, note, stamp); err != nil {
			return err
		}
		if _, err := tx.ClearFlag("captain_stale", "", "", id); err != nil {
			return err
		}
		result = map[string]any{"captain_id": id, "retired_at": stamp, "retired_by": retiredBy,
			"previous_state": row.State, "heartbeat_at": row.HeartbeatAt, "open_writers": writers,
			"transferred_to": transferredTo, "abandoned_intents": abandoned, "retained_writers": retained,
			"verification": request}
		receipt, err := contract.Canonical(result)
		if err != nil {
			return err
		}
		evidence, err := contract.Canonical(request)
		if err != nil {
			return err
		}
		return tx.SaveReceipt("captain-retirement", id, contract.Digest(evidence), receipt)
	})
	return result, err
}

func (a *App) TransferCaptain(ctx context.Context, id string, request contract.CaptainTransfer, actor string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		payload := map[string]any{"actor": actor, "request": request}
		result, err = replay(tx, "captain-transfer", &id, payload, func() (any, error) {
			source, err := captainRow(tx, id)
			if err != nil {
				return nil, err
			}
			if source.HeartbeatAt != request.ExpectedHeartbeatAt || source.SessionRef != request.SourceSessionRef {
				return nil, &Conflict{"Source Captain registration changed; inspect its binding and heartbeat again"}
			}
			destination, err := captainRow(tx, request.DestinationCaptainID)
			if err != nil {
				return nil, err
			}
			if destination.SessionRef != request.DestinationSessionRef {
				return nil, &Conflict{"Destination Captain binding changed; inspect the live registration again"}
			}
			sourceKey := recordedSessionKey(source.SessionRef, "")
			destinationKey := recordedSessionKey(destination.SessionRef, "")
			if !sourceKey.native() || !destinationKey.native() || sourceKey == destinationKey {
				return nil, &Conflict{"Transfer requires two distinct provider-scoped native Captain bindings"}
			}
			now := a.Clock().UTC()
			sourceGone, err := captainGone(source)
			if err != nil {
				return nil, err
			}
			if source.State == "ended" || now.Before(sourceGone) {
				return nil, &Conflict{"Source Captain must be stale and not already ended"}
			}
			destinationGone, err := captainGone(destination)
			if err != nil {
				return nil, err
			}
			if destination.State != "active" || !now.Before(destinationGone) {
				return nil, &Conflict{"Destination Captain must be live and active"}
			}
			writers, err := tx.OpenCaptainWriters(id)
			if err != nil {
				return nil, err
			}
			if err := tx.TransferCaptainWriters(id, destination.ID); err != nil {
				return nil, err
			}
			stamp := timestamp(now)
			note := firstRunes("Owner-directed transfer to "+destination.ID+": "+request.Reason, 16000)
			if err := tx.EndCaptain(id, note, stamp); err != nil {
				return nil, err
			}
			if _, err := tx.ClearFlag("captain_stale", "", "", id); err != nil {
				return nil, err
			}
			return map[string]any{
				"source_captain_id": id, "actor": actor, "transferred_at": stamp,
				"destination_heartbeat_at": destination.HeartbeatAt, "request": request,
				"transferred_writers_and_intents": writers,
			}, nil
		})
		return err
	})
	return result, err
}

type parsedCaptainPickup struct {
	contract.Pickup
	runtime string
	account string
}

func captainPickup(row storage.Captain) (parsedCaptainPickup, error) {
	var pickup parsedCaptainPickup
	if err := json.Unmarshal([]byte(row.PickupJSON), &pickup.Pickup); err != nil {
		return pickup, err
	}
	if pickup.Repositories == nil {
		return pickup, errors.New("Stored Captain repositories are not an object")
	}
	pickup.runtime = recordedSessionKey(row.SessionRef, textValue(pickup.Runtime)).runtime
	pickup.account = textValue(pickup.Account)
	return pickup, nil
}

func captainScope(row storage.Captain) (map[string]*string, error) {
	pickup, err := captainPickup(row)
	if err != nil || pickup.CharterRepositories == nil {
		return pickup.Repositories, err
	}
	scope := make(map[string]*string, len(*pickup.CharterRepositories))
	for _, id := range *pickup.CharterRepositories {
		scope[id] = pickup.Repositories[id]
	}
	return scope, nil
}

type observedSession struct {
	contract.NativeSession
	FirstSeen string `json:"first_seen"`
}

func storedSessions(raw string) ([]observedSession, error) {
	var sessions []observedSession
	if err := json.Unmarshal([]byte(raw), &sessions); err != nil {
		return nil, err
	}
	if sessions == nil {
		return nil, errors.New("Stored Captain sessions are not a list")
	}
	return sessions, nil
}

type captainWake struct {
	NextWakeSeconds int64 `json:"next_wake_seconds"`
}

func storedCaptainSchedule(row storage.Captain) (*int64, error) {
	if row.WakeJSON == nil {
		return nil, nil
	}
	var wake captainWake
	if err := json.Unmarshal([]byte(*row.WakeJSON), &wake); err != nil {
		return nil, err
	}
	return &wake.NextWakeSeconds, nil
}

// captainTimeout is the staleness window after the current heartbeat. A declared next
// wake extends it to that wake plus grace, never past the two-hour cap plus grace.
func captainTimeout(row storage.Captain) (time.Duration, error) {
	schedule, err := storedCaptainSchedule(row)
	if err != nil {
		return 0, err
	}
	if schedule == nil {
		return captainHeartbeatTimeout, nil
	}
	seconds := min(max(*schedule, 0), contract.MaxCaptainWakeSeconds)
	return max(captainHeartbeatTimeout, time.Duration(seconds)*time.Second+captainWakeGrace), nil
}

func captainGone(row storage.Captain) (time.Time, error) {
	heartbeat, err := time.Parse(time.RFC3339Nano, row.HeartbeatAt)
	if err != nil {
		return time.Time{}, err
	}
	if row.State == "ended" {
		return heartbeat, nil
	}
	timeout, err := captainTimeout(row)
	if err != nil {
		return time.Time{}, err
	}
	gone := heartbeat.Add(timeout)
	if row.EndingAt != nil {
		ending, err := time.Parse(time.RFC3339Nano, *row.EndingAt)
		if err != nil {
			return time.Time{}, err
		}
		if ending.Add(captainHandoffGrace).Before(gone) {
			gone = ending.Add(captainHandoffGrace)
		}
	}
	return gone, nil
}

func liveSnapshot(tx storage.Tx, now time.Time) ([]storage.Captain, map[string]storage.Captain, error) {
	rows, err := tx.AllCaptains()
	if err != nil {
		return nil, nil, err
	}
	live := map[string]storage.Captain{}
	registered := make([]storage.Captain, 0, len(rows))
	for _, row := range rows {
		if row.RegistryRemovalJSON != nil {
			continue
		}
		registered = append(registered, row)
		if row.State == "ended" {
			continue
		}
		gone, err := captainGone(row)
		if err != nil {
			return nil, nil, err
		}
		if now.Before(gone) {
			live[row.ID] = row
		}
	}
	return registered, live, nil
}

func (a *App) RegisterCaptain(ctx context.Context, request contract.CaptainRegistration, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "captain", key, request, func() (any, error) {
			if request.ParentID != nil {
				if _, err := captainRow(tx, *request.ParentID); err != nil {
					return nil, err
				}
			}
			id, err := a.ID()
			if err != nil {
				return nil, err
			}
			pickup, err := contract.Canonical(request.Pickup)
			if err != nil {
				return nil, err
			}
			if err := tx.InsertCaptain(id, request.SessionRef, request.CharterRevision, pickup, timestamp(a.Clock()), request.ParentID); err != nil {
				return nil, err
			}
			row, err := captainRow(tx, id)
			if err != nil {
				return nil, err
			}
			return captainView(tx, row, a.Clock().UTC())
		})
		return err
	})
	return result, err
}

func captainsMatchingSession(rows []storage.Captain, ref string) ([]storage.Captain, error) {
	scope := recordedSessionKey(ref, "")
	matches := []storage.Captain{}
	for _, row := range rows {
		if recordedSessionKey(row.SessionRef, "") != scope {
			continue
		}
		// Activity accepts opaque references, but they cannot route a conversation.
		if !scope.native() {
			matches = append(matches, row)
			continue
		}
		pickup, err := captainPickup(row)
		if err != nil {
			return nil, err
		}
		if pickup.runtime == scope.runtime {
			matches = append(matches, row)
		}
	}
	return matches, nil
}

func activityCaptain(tx storage.Tx, id, sessionRef string) (storage.Captain, error) {
	if id != "" {
		row, err := tx.Captain(id)
		if err == storage.ErrNotFound {
			return storage.Captain{}, nil
		}
		return row, err
	}
	rows, err := tx.OpenCaptainsBySession(sessionRef)
	if err != nil {
		return storage.Captain{}, err
	}
	matches, err := captainsMatchingSession(rows, sessionRef)
	if err != nil || len(matches) != 1 {
		return storage.Captain{}, err
	}
	return matches[0], nil
}

func captainActivityDue(row storage.Captain, now time.Time) (bool, error) {
	if row.ID == "" || row.State == "ended" || row.RegistryRemovalJSON != nil {
		return false, nil
	}
	previous, err := time.Parse(time.RFC3339Nano, row.HeartbeatAt)
	if err != nil {
		return false, err
	}
	return now.Sub(previous) >= captainActivityFloor, nil
}

func (a *App) dueActivityCaptain(ctx context.Context, id, sessionRef string) (string, error) {
	var captainID string
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		row, err := activityCaptain(tx, id, sessionRef)
		if err != nil {
			return err
		}
		due, err := captainActivityDue(row, a.Clock().Truncate(time.Microsecond))
		if due {
			captainID = row.ID
		}
		return err
	})
	return captainID, err
}

// CaptainActivity renews liveness without moving the recorded wake watermark.
func (a *App) CaptainActivity(ctx context.Context, id, sessionRef string) error {
	captainID, err := a.dueActivityCaptain(ctx, id, sessionRef)
	if err != nil || captainID == "" {
		return err
	}
	// Only due requests contend here; recheck before opening a write transaction.
	a.captainActivityMu.Lock()
	defer a.captainActivityMu.Unlock()
	if current, err := a.dueActivityCaptain(ctx, id, sessionRef); err != nil || current != captainID {
		return err
	}
	// Explicit heartbeats and other server instances may still win the store lock.
	return a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := activityCaptain(tx, id, sessionRef)
		if err != nil || row.ID != captainID {
			return err
		}
		now := a.Clock().Truncate(time.Microsecond)
		due, err := captainActivityDue(row, now)
		if err != nil || !due {
			return err
		}
		return tx.RefreshCaptainHeartbeat(row.ID, row.HeartbeatAt, timestamp(now))
	})
}

func (a *App) CaptainHeartbeat(ctx context.Context, id string, request contract.CaptainHeartbeat) (any, error) {
	defer a.inventories.begin(id)()
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := captainRow(tx, id)
		if err != nil {
			return err
		}
		order := map[string]int{"active": 0, "ending": 1, "ended": 2}
		if order[request.State] < order[row.State] {
			return &Conflict{"A Captain that is " + row.State + " cannot become " + request.State + ". Register a new Captain"}
		}
		if row.State == "ended" {
			if _, err := tx.Receipt("captain-transfer", id); err == nil {
				return &Conflict{"A transferred Captain cannot update its ended registration"}
			} else if err != storage.ErrNotFound {
				return err
			}
		}
		if request.Pickup != nil || request.CharterRevision != row.CharterRevision {
			pickup := contract.Pickup{Repositories: map[string]*string{}}
			if request.Pickup != nil {
				pickup = *request.Pickup
			}
			previous, err := captainPickup(row)
			if err != nil {
				return err
			}
			if pickup.MachineName == nil {
				pickup.MachineName = previous.MachineName
			}
			pickup.WorkspaceReadOnly = pickup.WorkspaceReadOnly || previous.WorkspaceReadOnly
			text, err := contract.Canonical(pickup)
			if err != nil {
				return err
			}
			if err := tx.CaptainPickup(id, text); err != nil {
				return err
			}
		}
		oldSessions, err := storedSessions(row.SessionsJSON)
		if err != nil {
			return err
		}
		seen := map[string]string{}
		for _, session := range oldSessions {
			if session.ID == "" || session.FirstSeen == "" {
				return errors.New("Stored Captain session has no id or first_seen")
			}
			seen[session.ID] = session.FirstSeen
		}
		now := timestamp(a.Clock())
		sessions := []observedSession{}
		for _, session := range request.Sessions {
			first, exists := seen[session.ID]
			if !exists {
				first = now
			}
			sessions = append(sessions, observedSession{session, first})
		}
		sessionJSON, err := contract.Canonical(sessions)
		if err != nil {
			return err
		}
		focus, err := contract.Canonical(request.Focus)
		if err != nil {
			return err
		}
		ending := row.EndingAt
		if !present(ending) && request.State == "ending" {
			ending = &now
		}
		compaction := row.CompactionCount
		if request.CompactionCount != nil {
			count, err := request.CompactionCount.Int64()
			if err != nil {
				return err
			}
			if compaction == nil || count > *compaction {
				compaction = &count
			}
		}
		wake, err := request.WakeCount.Int64()
		if err != nil {
			return err
		}
		wake = max(wake, row.WakeCount)
		if err := tx.CaptainHeartbeat(id, request.CharterRevision, request.State, focus, sessionJSON, now, wake,
			request.HandoffNote, ending, compaction); err != nil {
			return err
		}
		if request.State == "active" {
			if wake > row.WakeCount {
				if err := recordCaptainWake(tx, row, now); err != nil {
					return err
				}
			}
			if request.NextWakeSeconds != nil {
				if err := declareCaptainWake(tx, id, now, *request.NextWakeSeconds); err != nil {
					return err
				}
			}
		}
		row, err = captainRow(tx, id)
		if err != nil {
			return err
		}
		result, err = captainView(tx, row, a.Clock().UTC())
		return err
	})
	return result, err
}

func recordCaptainWake(tx storage.Tx, row storage.Captain, now string) error {
	body, err := contract.Canonical(now)
	if err != nil {
		return err
	}
	if row.WakeWatermarkJSON != nil {
		return tx.ReplaceReceiptResponse(storage.CaptainWakeWatermarkScope, row.ID, *row.WakeWatermarkJSON, body)
	}
	return tx.SaveReceipt(storage.CaptainWakeWatermarkScope, row.ID, contract.Digest(row.ID), body)
}

func declareCaptainWake(tx storage.Tx, id, now string, declared json.Number) error {
	seconds, err := declared.Int64()
	if err != nil {
		return err
	}
	body, err := contract.Canonical(captainWake{NextWakeSeconds: seconds})
	if err != nil {
		return err
	}
	key := storage.CaptainWakeKey(id, now)
	if _, err := tx.Receipt(storage.CaptainWakeScope, key); err == nil {
		return nil // A same-instant heartbeat already declared its wake.
	} else if err != storage.ErrNotFound {
		return err
	}
	return tx.SaveReceipt(storage.CaptainWakeScope, key, contract.Digest(body), body)
}

func (a *App) CaptainReinforcement(ctx context.Context, id string, request contract.Reinforcement) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := captainRow(tx, id)
		if err != nil {
			return err
		}
		now := a.Clock().UTC()
		current, err := reinforcement(row, now)
		if err != nil {
			return err
		}
		interval, err := request.Interval.Int64()
		if err != nil {
			return err
		}
		if interval > max(current.Interval, row.ReinforcedInterval) {
			return &Conflict{"Cannot acknowledge a future reinforcement interval"}
		}
		if err := tx.CaptainReinforcement(id, interval); err != nil {
			return err
		}
		row, err = captainRow(tx, id)
		if err != nil {
			return err
		}
		current, err = reinforcement(row, now)
		if err != nil {
			return err
		}
		result = current
		return nil
	})
	return result, err
}

func (a *App) CurrentCaptain(ctx context.Context, sessionRef string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		rows, current, err := liveSnapshot(tx, now)
		if err != nil {
			return err
		}
		scoped := rows
		if sessionRef != "" {
			if !recordedSessionKey(sessionRef, "").native() {
				scoped = nil
			} else {
				scoped, err = captainsMatchingSession(rows, sessionRef)
				if err != nil {
					return err
				}
			}
		}
		live := make([]storage.Captain, 0, len(current))
		for _, row := range scoped {
			if _, ok := current[row.ID]; ok {
				live = append(live, row)
			}
		}
		sort.Slice(live, func(i, j int) bool {
			if live[i].CreatedAt != live[j].CreatedAt {
				return live[i].CreatedAt < live[j].CreatedAt
			}
			return live[i].ID < live[j].ID
		})
		type candidate struct {
			ID         string `json:"id"`
			SessionRef string `json:"session_ref"`
		}
		candidates := []candidate{}
		for _, row := range live {
			if row.State == "active" {
				candidates = append(candidates, candidate{ID: row.ID, SessionRef: row.SessionRef})
			}
		}
		// Stale active registrations are diagnostics only: they are never routing destinations,
		// but reporting them keeps a missed heartbeat distinguishable from no Captain at all.
		type staleRegistration struct {
			ID          string `json:"id"`
			SessionRef  string `json:"session_ref"`
			HeartbeatAt string `json:"heartbeat_at"`
			StaleAt     string `json:"stale_at"`
		}
		superseded := map[string]bool{}
		for _, row := range rows {
			if row.ParentID != nil {
				superseded[*row.ParentID] = true
			}
		}
		stale := []staleRegistration{}
		for _, row := range scoped {
			if _, ok := current[row.ID]; ok || row.State != "active" || superseded[row.ID] {
				continue
			}
			gone, err := captainGone(row)
			if err != nil {
				return err
			}
			stale = append(stale, staleRegistration{ID: row.ID, SessionRef: row.SessionRef,
				HeartbeatAt: row.HeartbeatAt, StaleAt: timestamp(gone)})
		}
		sort.Slice(stale, func(i, j int) bool {
			if stale[i].HeartbeatAt != stale[j].HeartbeatAt {
				return stale[i].HeartbeatAt > stale[j].HeartbeatAt
			}
			return stale[i].ID < stale[j].ID
		})
		var captain *candidate
		status := "absent"
		reason := "No live active Captain and no stale active registration; ending and ended registrations are not routing destinations"
		if sessionRef != "" {
			reason = "No live active Captain with the exact provider-scoped native session binding"
		}
		if len(candidates) > 1 {
			status = "ambiguous"
			reason = fmt.Sprintf("%d live active Captains; no unique routing destination", len(candidates))
		} else if len(candidates) == 1 {
			reference := candidates[0].SessionRef
			if strings.TrimFunc(reference, func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }) == "" {
				status = "unbound"
				reason = "The live active Captain has no native session binding"
			} else {
				status = "routable"
				captain = &candidates[0]
				reason = "Unique live active registration; verify its session_ref and conversation link in the runtime"
			}
		} else if len(stale) > 0 {
			status = "stale"
			reason = fmt.Sprintf("No live active Captain; %d unsuperseded active registration(s) missed the heartbeat window "+
				"(latest heartbeat %s, stale since %s) and are unverified, not routing destinations; "+
				"a fresh heartbeat from the same registration restores routing, otherwise apply keeper recovery",
				len(stale), stale[0].HeartbeatAt, stale[0].StaleAt)
		}
		result = map[string]any{"captain": captain, "status": status, "candidates": candidates, "stale": stale,
			"reason": reason, "observed_at": timestamp(now)}
		return nil
	})
	return result, err
}

func (a *App) CaptainAction(ctx context.Context, itemID string, request contract.CaptainAction, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "captain-action:"+itemID, key, request, func() (any, error) {
			if _, err := requireActingCaptain(tx, request.CaptainID, "An ended Captain cannot act"); err != nil {
				return nil, err
			}
			row, err := tx.CurrentExecution(itemID)
			if err == storage.ErrNotFound {
				return nil, &Missing{"Work item not found"}
			}
			if err != nil {
				return nil, err
			}
			id, err := a.ID()
			if err != nil {
				return nil, err
			}
			if err := tx.InsertCaptainAction(id, row.ID, request.CaptainID, row.Version, request.Action, request.Reason, timestamp(a.Clock())); err != nil {
				return nil, err
			}
			return map[string]any{"id": id, "item_id": itemID, "execution_id": row.ID, "version": row.Version,
				"captain_id": request.CaptainID, "action": request.Action, "reason": request.Reason}, nil
		})
		return err
	})
	return result, err
}
