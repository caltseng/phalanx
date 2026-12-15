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
		if row.HeartbeatAt != request.ExpectedHeartbeatAt || row.SessionRef != request.SessionRef {
			return &Conflict{"Captain registration changed; inspect it and verify its native session again"}
		}
		identity := recordedSessionKey(row.SessionRef, "")
		resolvedLegacy := false
		if nativeID.MatchString(row.SessionRef) && row.SessionRef == request.SessionID &&
			(request.Outcome == "archived" || request.Outcome == "deleted") {
			// A positive native record lets the owner attest a legacy bare ID's runtime.
			// Not-found evidence cannot establish which runtime owns an unbound ID.
			for _, known := range nativePrefixes {
				if request.Runtime == known.runtime {
					identity = sessionKey{known.runtime, row.SessionRef}
					resolvedLegacy = true
					break
				}
			}
		}
		if identity.runtime == "" || (identity.id == row.SessionRef && !resolvedLegacy) ||
			identity.runtime != request.Runtime || identity.id != request.SessionID {
			return &Conflict{"Removal requires the exact native session identity and matching runtime; unresolved bindings must be retained"}
		}
		now := a.Clock().UTC()
		if request.ObservedAt.Time.After(now) || now.Sub(request.ObservedAt.Time) > 5*time.Minute {
			return &Conflict{"Native-session verification must be within the last five minutes"}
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

func captainPickup(row storage.Captain) (contract.Pickup, error) {
	var pickup contract.Pickup
	if err := json.Unmarshal([]byte(row.PickupJSON), &pickup); err != nil {
		return pickup, err
	}
	if pickup.Repositories == nil {
		return pickup, errors.New("Stored Captain repositories are not an object")
	}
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

// captainDispatchScope returns the Captain's declared runtime and account, inferring
// the runtime from a recognized native session reference when none was declared.
func captainDispatchScope(row storage.Captain) (string, string, error) {
	var pickup contract.Pickup
	if err := json.Unmarshal([]byte(row.PickupJSON), &pickup); err != nil {
		return "", "", err
	}
	runtime, account := recordedSessionKey(row.SessionRef, "").runtime, ""
	if pickup.Runtime != nil {
		runtime = *pickup.Runtime
	}
	if pickup.Account != nil {
		account = *pickup.Account
	}
	return runtime, account, nil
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
	WakeAt          string `json:"wake_at,omitempty"`
	NextWakeSeconds *int64 `json:"next_wake_seconds,omitempty"`
}

func storedCaptainWake(row storage.Captain) (captainWake, error) {
	var wake captainWake
	if row.WakeJSON == nil {
		return wake, nil
	}
	err := json.Unmarshal([]byte(*row.WakeJSON), &wake)
	return wake, err
}

// captainTimeout is the staleness window after the current heartbeat. A declared next
// wake extends it to that wake plus grace, never past the two-hour cap plus grace.
func captainTimeout(row storage.Captain) (time.Duration, error) {
	wake, err := storedCaptainWake(row)
	if err != nil {
		return 0, err
	}
	if wake.NextWakeSeconds == nil {
		return captainHeartbeatTimeout, nil
	}
	seconds := min(max(*wake.NextWakeSeconds, 0), contract.MaxCaptainWakeSeconds)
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
	scope := scopedSessionKey(ref)
	matches := []storage.Captain{}
	for _, row := range rows {
		if scope.runtime == "" {
			// Activity accepts exact opaque references, but they cannot route a conversation.
			if row.SessionRef == ref {
				matches = append(matches, row)
			}
			continue
		}
		if scopedSessionKey(row.SessionRef) != scope {
			continue
		}
		runtime, _, err := captainDispatchScope(row)
		if err != nil {
			return nil, err
		}
		if runtime == scope.runtime {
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
		if request.Pickup != nil || request.CharterRevision != row.CharterRevision {
			pickup := contract.Pickup{Repositories: map[string]*string{}}
			if request.Pickup != nil {
				pickup = *request.Pickup
				pickup.VerifiedRecoveryExecutions = nil
			}
			if pickup.MachineName == nil {
				previous, err := captainPickup(row)
				if err != nil {
					return err
				}
				pickup.MachineName = previous.MachineName
			}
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
		if err := recordCaptainWake(tx, row, now, wake, request); err != nil {
			return err
		}
		if request.State == "active" && request.Pickup != nil && request.Pickup.CharterRepositories != nil {
			if err := a.recoverUncovered(tx, id, request.Pickup.Repositories, request.Pickup.VerifiedRecoveryExecutions); err != nil {
				return err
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

func recordCaptainWake(tx storage.Tx, row storage.Captain, now string, count int64, request contract.CaptainHeartbeat) error {
	wake, err := storedCaptainWake(row)
	if err != nil {
		return err
	}
	previousSchedule := wake.NextWakeSeconds
	wake.NextWakeSeconds = nil
	newWake := request.State == "active" && count > row.WakeCount
	if newWake {
		wake.WakeAt = now
	}
	if request.State == "active" && request.NextWakeSeconds != nil {
		seconds, err := request.NextWakeSeconds.Int64()
		if err != nil {
			return err
		}
		wake.NextWakeSeconds = &seconds
	}
	if wake.WakeAt == "" && wake.NextWakeSeconds == nil {
		return nil
	}
	body, err := contract.Canonical(wake)
	if err != nil {
		return err
	}
	key := storage.CaptainWakeKey(row.ID, now)
	if _, err := tx.Receipt(storage.CaptainWakeScope, key); err == nil {
		if row.HeartbeatAt == now && row.WakeJSON != nil &&
			(newWake || (previousSchedule == nil && wake.NextWakeSeconds != nil)) {
			return tx.ReplaceReceiptResponse(storage.CaptainWakeScope, key, *row.WakeJSON, body)
		}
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
			if scopedSessionKey(sessionRef).runtime == "" {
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
