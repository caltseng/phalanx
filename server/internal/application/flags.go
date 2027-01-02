package application

import (
	"context"
	"fmt"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	derivedLimit          = 200
	queueBacklogDelay     = 30 * time.Minute
	activeOverdueDelay    = 90 * time.Minute
	captainIdleDelay      = time.Hour
	writerLaunchDelay     = 10 * time.Minute
	writerProgressDelay   = 2 * time.Hour
	observationStaleDelay = 15 * time.Minute
	// The reconciler also stops polling a post-merge check this long after check-in.
	deploymentMissingDelay = 24 * time.Hour
)

type FlagView struct {
	contract.FlagKey
	Reason      string `json:"reason"`
	Recovery    string `json:"recovery"`
	FirstSeen   string `json:"first_seen"`
	NotifyOwner bool   `json:"notify_owner"`
	Source      string `json:"source"`
	SessionID   string `json:"session_id,omitempty"`
}

func elapsedSeconds(now, then time.Time) float64 {
	return float64(now.UnixMicro()-then.UnixMicro()) / 1000000
}

func uniqueStrings(values []string) []string {
	result, seen := []string{}, map[string]bool{}
	for _, value := range values {
		if !seen[value] {
			result, seen[value] = append(result, value), true
		}
	}
	return result
}

func serverFlag(kind, reason, recovery, stamp string, subject contract.FlagKey, notify bool) FlagView {
	subject.Kind = kind
	return FlagView{FlagKey: subject, Reason: reason, Recovery: recovery, FirstSeen: stamp,
		NotifyOwner: notify, Source: "server"}
}

func storedFlag(row storage.FlagRecord) FlagView {
	return FlagView{FlagKey: contract.FlagKey{Kind: row.Kind, ItemID: row.ItemID, ExecutionID: row.ExecutionID, CaptainID: row.CaptainID},
		Reason: row.Reason, Recovery: row.Recovery, FirstSeen: row.FirstSeen, NotifyOwner: row.NotifyOwner, Source: "stored"}
}

// ownerAction is the problem a Captain escalated to the owner. An execution has one, whose
// captain_id names the live Captain that last escalated it.
const ownerAction = "owner_action"

// writerStartupPrompt says that a writer's client waits for the owner before its first message.
const writerStartupPrompt = "writer_startup_prompt"

// openEscalation returns the execution's open escalation, whichever Captain raised it, after
// verifying that a live Captain is acting.
func (a *App) openEscalation(tx storage.Tx, key contract.FlagKey) (*storage.FlagRecord, error) {
	if key.ItemID == "" || key.ExecutionID == "" || key.CaptainID == "" {
		return nil, &Conflict{"An escalation names its item, execution and the Captain acting on it"}
	}
	_, live, err := liveSnapshot(tx, a.Clock().UTC())
	if err != nil {
		return nil, err
	}
	if _, ok := live[key.CaptainID]; !ok {
		return nil, &Conflict{"Captain " + key.CaptainID + " is not live; only a live Captain escalates to the owner or clears an escalation"}
	}
	if _, err := executionRow(tx, key.ItemID, key.ExecutionID); err != nil {
		return nil, err
	}
	rows, err := tx.StoredFlags(key.ExecutionID)
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		if row.Kind == ownerAction && row.ItemID == key.ItemID {
			return &row, nil
		}
	}
	return nil, nil
}

func (a *App) RaiseFlag(ctx context.Context, request contract.Flag) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		now := timestamp(a.Clock())
		firstSeen := now
		if request.Kind == ownerAction {
			open, err := a.openEscalation(tx, request.FlagKey)
			if err != nil {
				return err
			}
			if open != nil {
				firstSeen = open.FirstSeen
				if _, err := tx.ClearFlag(open.Kind, open.ItemID, open.ExecutionID, open.CaptainID); err != nil {
					return err
				}
			}
		}
		row, err := tx.RaiseFlag(storage.FlagRecord{Kind: request.Kind, ItemID: request.ItemID, ExecutionID: request.ExecutionID,
			CaptainID: request.CaptainID, Reason: request.Reason, Recovery: request.Recovery, NotifyOwner: request.NotifyOwner,
			FirstSeen: firstSeen, UpdatedAt: now})
		if err != nil {
			return err
		}
		result = storedFlag(row)
		return nil
	})
	return result, err
}

func (a *App) ClearFlag(ctx context.Context, request contract.FlagKey) (any, error) {
	var result any
	if reviewableMergeFlag(request.Kind) {
		return nil, &Conflict{"Record the outcome of reviewing this merge with `review-flag`; it cannot be cleared without one"}
	}
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		captainID := request.CaptainID
		if request.Kind == ownerAction {
			open, err := a.openEscalation(tx, request)
			if err != nil {
				return err
			}
			if open != nil {
				captainID = open.CaptainID
			}
		}
		cleared, err := tx.ClearFlag(request.Kind, request.ItemID, request.ExecutionID, captainID)
		if err != nil {
			return err
		}
		result = map[string]bool{"cleared": cleared}
		return nil
	})
	return result, err
}

func captainStaleFlags(current pickupContext) ([]FlagView, error) {
	result := []FlagView{}
	for _, row := range current.AllCaptains {
		if row.State == "ended" {
			continue
		}
		if _, live := current.Live[row.ID]; live {
			continue
		}
		if len(result) >= derivedLimit {
			break
		}
		gone, err := captainGone(row)
		if err != nil {
			return nil, err
		}
		heartbeat, err := time.Parse(time.RFC3339Nano, row.HeartbeatAt)
		if err != nil {
			return nil, err
		}
		reason := "No heartbeat since " + row.HeartbeatAt
		if row.EndingAt != nil && gone.Before(heartbeat.Add(captainHeartbeatTimeout)) {
			reason = "Ending since " + *row.EndingAt + " without finishing its handoff"
		}
		result = append(result, serverFlag("captain_stale", reason,
			"Verify the exact native Captain and shared API availability; stale is not proof of native loss. "+
				"Resume the same available Captain; replace only for verified native loss/degradation, never an API outage or unknown status. "+
				"Reconcile pending successors and writer nonces before recovery. After verified native loss or inactivity, "+
				"a live Captain retires it with `phx shift retire-captain`. Its creator archives it only after "+
				"a clean handoff and local-work preservation checks.",
			timestamp(gone), contract.FlagKey{CaptainID: row.ID}, false))
	}
	return result, nil
}

// needsCaptain excludes flags about the coordination processes themselves, which matter only while there is work,
// and sessions left open, which never block work.
func needsCaptain(flag FlagView) bool {
	return !flag.NotifyOwner && flag.Kind != "captain_stale" && flag.Kind != "reconciler_stale" && flag.Kind != "orphan_session"
}

// noLiveCaptainFlags is the one derived notice for the owner: without a Captain, nobody else acts on
// open work or on the problems already found.
func noLiveCaptainFlags(tx storage.Tx, current pickupContext, known []FlagView) ([]FlagView, error) {
	if len(current.Live) > 0 {
		return nil, nil
	}
	oldest, err := tx.OldestOpenWork()
	if err != nil {
		return nil, err
	}
	reason, captainID := "No live Captain while open work exists", ""
	if oldest == nil {
		for index := range known {
			if needsCaptain(known[index]) && (oldest == nil || known[index].FirstSeen < *oldest) {
				oldest = &known[index].FirstSeen
			}
		}
		if oldest == nil {
			return nil, nil
		}
		reason = "No live Captain to handle the open problems"
	}
	first, err := time.Parse(time.RFC3339Nano, *oldest)
	if err != nil {
		return nil, err
	}
	var last *storage.Captain
	for index := range current.AllCaptains {
		row := &current.AllCaptains[index]
		if last == nil || row.HeartbeatAt > last.HeartbeatAt || row.HeartbeatAt == last.HeartbeatAt && row.ID > last.ID {
			last = row
		}
	}
	for _, row := range current.AllCaptains {
		if row.State == "ended" && (last == nil || row.ID != last.ID) {
			continue
		}
		gone, err := captainGone(row)
		if err != nil {
			return nil, err
		}
		if gone.After(first) {
			first = gone
		}
	}
	if last != nil {
		captainID = last.ID
		reason += ". Last Captain " + last.ID + " (" + last.SessionRef + ") heartbeat " + last.HeartbeatAt
		if present(last.HandoffNote) {
			reason += ". Handoff note: " + *last.HandoffNote
		}
	}
	return []FlagView{serverFlag("no_live_captain", firstRunes(reason, 16000),
		"The keeper verifies API and native availability before recovery; resume the same available Captain. "+
			"An API outage or unknown native status must not spawn a replacement. Start only for verified native loss/degradation "+
			"or authoritative empty/ended history, respecting pending successors, handoff grace and charter stop conditions.",
		timestamp(first), contract.FlagKey{CaptainID: captainID}, true)}, nil
}

func firstRunes(value string, maximum int) string {
	if utf8.RuneCountInString(value) <= maximum {
		return value
	}
	return string([]rune(value)[:maximum])
}

func idleCaptainFlags(tx storage.Tx, now time.Time, current pickupContext) ([]FlagView, error) {
	result := []FlagView{}
	if len(current.Live) == 0 {
		return result, nil
	}
	rows, err := tx.OverdueQueue(now.UnixMicro() / 1000)
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		decision, err := pickupDecision(row, now, current)
		if err != nil {
			return nil, err
		}
		if decision.Eligible &&
			current.Capacity.BuildingWriters < current.Capacity.MaxBuildingWriters &&
			current.Capacity.ActiveWriters < current.Capacity.MaxWriters &&
			*row.ReadySince > now.Add(-captainIdleDelay).UnixMicro()/1000 {
			result = append(result, serverFlag("idle_capacity_with_queued_work",
				fmt.Sprintf("Eligible work queued with idle capacity; Building %d/%d, Total %d/%d",
					current.Capacity.BuildingWriters, current.Capacity.MaxBuildingWriters,
					current.Capacity.ActiveWriters, current.Capacity.MaxWriters),
				"A scoped Captain runs shift launch --fill and creates/confirms each returned native session before other coordination",
				timestamp(time.UnixMilli(*row.ReadySince).UTC()),
				contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ID}, false))
			if len(result) >= derivedLimit {
				break
			}
			continue
		}
		if *row.ReadySince > now.Add(-queueBacklogDelay).UnixMicro()/1000 {
			continue
		}
		kind, reason, recovery := "", "", ""
		switch {
		case decision.Eligible:
			if *row.ReadySince > now.Add(-captainIdleDelay).UnixMicro()/1000 {
				continue
			}
			kind = "captain_idle_with_work"
			reason = fmt.Sprintf("Dispatch overdue: runnable for 60 min with no registered writer; %d of %d writer slots occupied",
				current.Capacity.ActiveWriters, current.Capacity.MaxWriters)
			recovery = "A Captain launches it, or records a valid dependency, sequence or hold reason"
		// These waits resolve themselves or show their own reason on the item.
		case slices.Contains([]string{"paused", "capacity", "held", "retry", "not_ready", "closing"}, decision.Code):
			continue
		default:
			kind, reason, recovery = "pickup_blocked", *decision.Reason, decision.Trigger
		}
		delay := queueBacklogDelay
		if kind == "captain_idle_with_work" {
			delay = captainIdleDelay
		}
		result = append(result, serverFlag(kind, reason, recovery,
			timestamp(time.UnixMilli(*row.ReadySince).UTC().Add(delay)),
			contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ID}, false))
		if len(result) >= derivedLimit {
			break
		}
	}
	return result, nil
}

func launchWait(id, nonce, created string, now time.Time) (*Wait, error) {
	stamp, err := time.Parse(time.RFC3339Nano, created)
	if err != nil {
		return nil, err
	}
	age := max(int64(0), int64(elapsedSeconds(now, stamp)))
	detail := " (handoff pending)"
	if !now.Before(stamp.Add(writerLaunchDelay)) {
		detail = " (recovery overdue)"
	}
	return &Wait{
		Reason: fmt.Sprintf("Native writer launch unconfirmed for %d s%s; reserved since %s. A reserved stage does not prove a native writer is running.",
			age, detail, created),
		Trigger: "Inspect a fresh full native inventory for full nonce " + nonce + ", writer " + id + ". " +
			"Confirm the exact matching session. Only if none exists and no create is in flight, the owning Captain " +
			"replays `shift launch` and creates/confirms once with the same nonce. If inventory or replay is inconclusive, " +
			"retain the reservation and report the recovery blocker.",
	}, nil
}

func writerFlags(rows []storage.FlagWriter, now time.Time, current pickupContext) ([]FlagView, error) {
	result := []FlagView{}
	for _, row := range rows[:min(len(rows), derivedLimit)] {
		subject := contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ExecutionID, CaptainID: row.CaptainID}
		created, err := time.Parse(time.RFC3339Nano, row.CreatedAt)
		if err != nil {
			return nil, err
		}
		if row.ConfirmedAt == nil && !now.Before(created.Add(writerLaunchDelay)) {
			wait, err := launchWait(row.ID, row.Nonce, row.CreatedAt, now)
			if err != nil {
				return nil, err
			}
			result = append(result, serverFlag("launch_unconfirmed", wait.Reason, wait.Trigger,
				timestamp(created.Add(writerLaunchDelay)), subject, false))
		}
		capacityWait := buildingRequestBlocked(current.Capacity, row.ID, row.Building, row.BuildingRequestedAt)
		if row.State == "busy" && !capacityWait && !row.DeliveryHeld {
			moved, err := time.Parse(time.RFC3339Nano, row.LastAdvancedAt)
			if err != nil {
				return nil, err
			}
			for _, text := range []*string{row.LastProgressAt, row.ConfirmedAt} {
				if present(text) {
					stamp, err := time.Parse(time.RFC3339Nano, *text)
					if err != nil {
						return nil, err
					}
					if stamp.After(moved) {
						moved = stamp
					}
				}
			}
			if !now.Before(moved.Add(writerProgressDelay)) {
				layout := "2006-01-02T15:04:05"
				if moved.Nanosecond() != 0 {
					layout += ".000000"
				}
				reason := "Busy with no progress or stage advance since " + moved.Format(layout+"-07:00")
				result = append(result, serverFlag("no_progress", reason, "Check the session, then nudge or replace it",
					timestamp(moved.Add(writerProgressDelay)), subject, false))
			}
		}
		if row.State == "stopped" || row.State == "error" {
			stamp := created
			if present(row.StateReportedAt) {
				stamp, err = time.Parse(time.RFC3339Nano, *row.StateReportedAt)
				if err != nil {
					return nil, err
				}
			}
			result = append(result, serverFlag("writer_stopped", "Writer reported "+row.State+" without a result",
				"Resume the same session or replace the writer", timestamp(stamp), subject, false))
		}
	}
	return result, nil
}

func sessionFlags(tx storage.Tx, rows []storage.FlagWriter, now time.Time, current pickupContext, scoped bool) ([]FlagView, error) {
	type reportedSession struct {
		observedSession
		CaptainID string
	}
	reported := map[string]reportedSession{}
	for _, captain := range current.AllCaptains {
		if _, live := current.Live[captain.ID]; !live {
			continue
		}
		sessions, err := storedSessions(captain.SessionsJSON)
		if err != nil {
			return nil, err
		}
		for _, session := range sessions {
			if session.ID == "" || session.FirstSeen == "" {
				return nil, fmt.Errorf("Stored native session has no id or first_seen")
			}
			if known, exists := reported[session.ID]; exists {
				session.FirstSeen = min(session.FirstSeen, known.FirstSeen)
				if session.WriterNonce == nil {
					session.WriterNonce = known.WriterNonce
				}
				if session.Availability == nil {
					session.Availability = known.Availability
				}
				if session.Aliases == nil {
					session.Aliases = known.Aliases
				}
			}
			reported[session.ID] = reportedSession{session, captain.ID}
		}
	}
	if len(reported) == 0 {
		return []FlagView{}, nil
	}
	references, err := tx.RegisteredSessionReferences()
	if err != nil {
		return nil, err
	}
	successors := map[string]bool{}
	scopes := map[string]map[string]bool{}
	for _, reference := range references {
		key := recordedSessionKey(reference.Reference, "")
		if key.runtime == "" && nativeID.MatchString(key.id) {
			key.runtime = reference.Runtime
		}
		if scopes[key.id] == nil {
			scopes[key.id] = map[string]bool{}
		}
		scopes[key.id][key.runtime] = true
	}
	// An identity claimed by more than one reported session is ambiguous and proves nothing.
	claims := sessionAliasIndex{}
	for _, session := range reported {
		claims.add(session.observedSession)
	}
	aliasRegistered := func(session reportedSession) bool {
		runtime := textValue(session.Runtime)
		for _, alias := range session.Aliases {
			key := recordedSessionKey(alias, "")
			if key.runtime != "" && key.runtime != runtime || len(claims[key.id]) != 1 {
				continue
			}
			if scopes[key.id][""] || scopes[key.id][runtime] {
				return true
			}
		}
		return false
	}
	for _, captain := range current.AllCaptains {
		if handingOff(captain) {
			successors["phx captain "+firstRunes(captain.ID, 8)] = true
		}
	}
	byNonce := map[string]storage.FlagWriter{}
	for _, row := range rows {
		byNonce[row.Nonce] = row
	}
	sessionIDs := make([]string, 0, len(reported))
	sessions := make([]reportedSession, 0, len(reported))
	for id, session := range reported {
		sessionIDs = append(sessionIDs, id)
		sessions = append(sessions, session)
	}
	archived, err := tx.ArchivedSessions(sessionIDs)
	if err != nil {
		return nil, err
	}
	sort.SliceStable(sessions, func(i, j int) bool {
		a, b := sessions[i], sessions[j]
		return a.FirstSeen < b.FirstSeen || a.FirstSeen == b.FirstSeen && a.ID < b.ID
	})
	result := []FlagView{}
	for _, session := range sessions {
		availability := textValue(session.Availability)
		if availability == "missing" || availability == "deleted" {
			continue
		}
		id, name := session.ID, session.Name
		if name == "" {
			return nil, fmt.Errorf("Stored native session has no name")
		}
		runtime := textValue(session.Runtime)
		registrations := scopes[normalizeSessionID(id)]
		registered := len(registrations) > 0
		if nativeID.MatchString(id) && runtime != "" {
			registered = registrations[""] || registrations[runtime]
		}
		if archived[id] || registered || successors[name] || aliasRegistered(session) {
			continue
		}
		nonce := textValue(session.WriterNonce)
		writer, bound := byNonce[nonce]
		if scoped && !bound {
			continue
		}
		stamp, err := time.Parse(time.RFC3339Nano, session.FirstSeen)
		if err != nil {
			return nil, err
		}
		captainID := session.CaptainID
		label := "Session " + id + " (" + name + ")"
		if !bound {
			flag := serverFlag("orphan_session", label+" has no registered writer or Captain",
				"A Captain archives it if its work is done or abandoned, or stops it and reports it to the owner",
				timestamp(stamp), contract.FlagKey{CaptainID: captainID}, false)
			flag.SessionID = id
			result = append(result, flag)
		} else if writer.SessionID != nil {
			reference := writer.Nonce
			if present(writer.SessionID) {
				reference = *writer.SessionID
			}
			flag := serverFlag("duplicate_writer", label+" carries item "+writer.ItemID+", whose writer is "+reference,
				"A Captain stops and archives the unregistered session", timestamp(stamp),
				contract.FlagKey{ItemID: writer.ItemID, ExecutionID: writer.ExecutionID, CaptainID: captainID}, false)
			flag.SessionID = id
			result = append(result, flag)
		}
		if len(result) >= derivedLimit {
			break
		}
	}
	return result, nil
}

const retainedWriterPrefix = "Retained for live writer "

func archiveFlags(tx storage.Tx, writers []storage.FlagWriter, captains []storage.Captain) ([]FlagView, error) {
	rows, err := tx.UnresolvedArchives(derivedLimit)
	if err != nil {
		return nil, err
	}
	result := []FlagView{}
	ended := map[string]string{}
	for _, captain := range captains {
		if captain.State == "ended" {
			ended[captain.ID] = recordedSessionKey(captain.SessionRef, "").id
		}
	}
	retention := map[string]string{}
	for _, writer := range writers {
		if session := ended[writer.CaptainID]; session != "" && writer.ConfirmedAt != nil && present(writer.SessionID) {
			retention[writer.ID] = session
		}
	}
	for _, row := range rows {
		stamp, err := time.Parse(time.RFC3339Nano, row.UpdatedAt)
		if err != nil {
			return nil, err
		}
		recovery := "A Captain preserves any local work and closes the session through its creator. Do not retry a refused archive."
		if row.Outcome == "blocked" && strings.HasPrefix(row.Reason, retainedWriterPrefix) {
			writerID, reason, ok := strings.Cut(strings.TrimPrefix(row.Reason, retainedWriterPrefix), ": ")
			if ok && strings.TrimSpace(reason) != "" && retention[writerID] == recordedSessionKey(row.SessionID, "").id {
				// Nobody acts on a verified retention until its named writer ends.
				continue
			}
			recovery = "Retention is no longer verified. Recheck the exact session and resume creator-owned cleanup."
		}
		flag := serverFlag("orphan_session", "Session "+row.SessionID+" archive "+row.Outcome+": "+row.Reason,
			recovery, timestamp(stamp), contract.FlagKey{}, false)
		flag.SessionID = row.SessionID
		result = append(result, flag)
	}
	return result, nil
}

// holdNamesOwner reports whether a hold records "<responsible role>: <reason>", as the hold commands write it.
func holdNamesOwner(hold *Wait) bool {
	owner, reason, ok := strings.Cut(hold.Reason, ": ")
	return ok && strings.TrimSpace(owner) != "" && strings.TrimSpace(reason) != ""
}

func activeOverdueFlags(tx storage.Tx, now time.Time, known []FlagView, holds map[string]string, executionID string) ([]FlagView, error) {
	byExecution := map[string][]FlagView{}
	for _, flag := range known {
		byExecution[flag.ExecutionID] = append(byExecution[flag.ExecutionID], flag)
	}
	rows, err := tx.ActiveOverdue(timestamp(now.Add(-activeOverdueDelay)), executionID)
	if err != nil {
		return nil, err
	}
	result := []FlagView{}
	for _, row := range rows {
		started, err := time.Parse(time.RFC3339Nano, row.StartedAt)
		if err != nil {
			return nil, err
		}
		state, err := readState([]byte(row.StateJSON))
		if err != nil {
			return nil, err
		}
		if holds[row.ID] != "" || row.Held && state.ExternalHold != nil && holdNamesOwner(state.ExternalHold) {
			continue
		}
		if len(result) >= derivedLimit {
			break
		}
		evidence, recovery := []string{}, []string{}
		if row.Held {
			evidence = append(evidence, "The recorded hold names no responsible owner or reason")
			recovery = append(recovery, "Record the hold again with --actor and --reason, or clear it")
		}
		if state.Wait != nil {
			evidence = append(evidence, "Recorded wait: "+state.Wait.Reason)
			recovery = append(recovery, "Recorded resume trigger: "+state.Wait.Trigger)
		}
		for _, flag := range byExecution[row.ID] {
			evidence = append(evidence, flag.Kind+": "+flag.Reason)
			recovery = append(recovery, flag.Recovery)
		}
		text := func(value *string) string {
			if value == nil {
				return "None"
			}
			return *value
		}
		if present(row.ProgressNote) {
			evidence = append(evidence, "Writer report at "+text(row.LastProgressAt)+": "+*row.ProgressNote)
		}
		if row.Action != nil {
			evidence = append(evidence, "Captain "+text(row.ActionCaptainID)+" recorded "+*row.Action+" at "+
				text(row.ActionCreatedAt)+": "+text(row.ActionReason))
		}
		actor := "An in-scope Captain (no registered writer)"
		if present(row.WriterID) {
			actor = "Writer " + *row.WriterID
			if present(row.SessionID) {
				actor += " (session " + *row.SessionID + ")"
			}
			actor += "; Captain " + text(row.CaptainID) + " coordinates"
		}
		detail := "No concrete blocker or resume trigger is recorded; assessment needed."
		if len(evidence) > 0 {
			detail = strings.Join(evidence, "; ")
		}
		age := elapsedSeconds(now, started)
		reason := fmt.Sprintf("Active work overdue: %.2f elapsed minutes (%s s) since %s; stage %s, status %s. ",
			age/60, strconv.FormatFloat(age, 'g', 6, 64), row.StartedAt, row.Stage, row.Status) + detail
		action := "Assessment/action actor: " + actor + ". " + strings.Join(uniqueStrings(recovery), "; ") +
			". Inspect current delivery evidence, take the next authorized unblocking action, and record the concrete blocker, " +
			"responsible actor and resume trigger if still waiting. Age alone authorizes no cancellation, replacement or merge."
		captainID := ""
		if row.CaptainID != nil {
			captainID = *row.CaptainID
		}
		result = append(result, serverFlag("active_overdue", firstRunes(reason, 16000), firstRunes(action, 16000),
			timestamp(started.Add(activeOverdueDelay)), contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ID, CaptainID: captainID}, false))
	}
	return result, nil
}

func scopedFlagContext(tx storage.Tx, now time.Time) (pickupContext, error) {
	var current pickupContext
	var err error
	current.AllCaptains, current.Live, err = liveSnapshot(tx, now)
	if err != nil {
		return current, err
	}
	if current.Holds, err = liveCaptainHolds(tx, current.Live); err != nil {
		return current, err
	}
	current.admissionContext, err = admissionSnapshot(tx, nil, now)
	return current, err
}

func executionFlags(tx storage.Tx, now time.Time, executionID string, snapshot *pickupContext) ([]FlagView, error) {
	stored, err := tx.StoredFlags(executionID)
	if err != nil {
		return nil, err
	}
	writers, err := tx.FlagWriters(executionID)
	if err != nil {
		return nil, err
	}
	starting := map[string]bool{}
	for _, writer := range writers {
		if writer.ConfirmedAt == nil {
			starting[writer.ExecutionID] = true
		}
	}
	flags := []FlagView{}
	coveredMerges := map[string]bool{}
	for _, row := range stored {
		if row.Kind == writerStartupPrompt && !starting[row.ExecutionID] {
			continue // That writer started or ended, so nobody has to answer anything.
		}
		if row.ItemID != "" && row.ExecutionID != "" &&
			(row.Kind == mergeOutsideCheckInTarget || row.Kind == independentReviewGateViolation) {
			covered, known := coveredMerges[row.ExecutionID]
			if !known {
				covered, err = mergeCoveredBySuccessor(tx, row.ItemID, row.ExecutionID, nil)
				if err != nil {
					return nil, err
				}
				coveredMerges[row.ExecutionID] = covered
			}
			if covered {
				continue
			}
		}
		flag := storedFlag(row)
		if reviewableMergeFlag(row.Kind) {
			flag.Recovery += reviewMergeRecovery
		}
		flags = append(flags, flag)
	}
	var current pickupContext
	if snapshot != nil {
		current = *snapshot
	} else if executionID == "" {
		current, err = pickupSnapshot(tx, now)
	} else {
		current, err = scopedFlagContext(tx, now)
	}
	if err != nil {
		return nil, err
	}
	appendFlags := func(values []FlagView, failure error) error {
		flags = append(flags, values...)
		return failure
	}
	if executionID == "" {
		if err := appendFlags(captainStaleFlags(current)); err != nil {
			return nil, err
		}
		if err := appendFlags(successorFlags(tx, now, current)); err != nil {
			return nil, err
		}
		if err := appendFlags(idleCaptainFlags(tx, now, current)); err != nil {
			return nil, err
		}
	}
	if err := appendFlags(writerFlags(writers, now, current)); err != nil {
		return nil, err
	}
	if err := appendFlags(sessionFlags(tx, writers, now, current, executionID != "")); err != nil {
		return nil, err
	}
	if executionID == "" {
		if err := appendFlags(archiveFlags(tx, writers, current.AllCaptains)); err != nil {
			return nil, err
		}
	}
	if err := appendFlags(observationFlags(tx, now, executionID)); err != nil {
		return nil, err
	}
	if err := appendFlags(quarantineFlags(tx, now, executionID)); err != nil {
		return nil, err
	}
	if err := appendFlags(hostMergeFlags(tx, executionID, current.Live, now)); err != nil {
		return nil, err
	}
	if executionID == "" {
		if err := appendFlags(reconcilerStaleFlags(tx, now)); err != nil {
			return nil, err
		}
	}
	if err := appendFlags(activeOverdueFlags(tx, now, flags, current.Holds, executionID)); err != nil {
		return nil, err
	}
	if executionID == "" {
		if err := appendFlags(noLiveCaptainFlags(tx, current, flags)); err != nil {
			return nil, err
		}
	}
	sort.SliceStable(flags, func(i, j int) bool {
		return flags[i].FirstSeen < flags[j].FirstSeen || flags[i].FirstSeen == flags[j].FirstSeen && flags[i].Kind < flags[j].Kind
	})
	return flags, nil
}

type flagSubject struct {
	Title        string  `json:"title"`
	RepositoryID string  `json:"repository_id"`
	PRURL        *string `json:"pr_url"`
}

// flagSubjects names each flagged execution's work, which need not be on any loaded board page.
func flagSubjects(tx storage.Tx, flags []FlagView) (map[string]flagSubject, error) {
	result := map[string]flagSubject{}
	ids := []string{}
	for _, flag := range flags {
		if flag.ExecutionID != "" {
			ids = append(ids, flag.ExecutionID)
		}
	}
	if len(ids) == 0 {
		return result, nil
	}
	rows, err := tx.FlagSubjects(uniqueStrings(ids))
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		result[row.ExecutionID] = flagSubject{itemTitle(row.DisplayTitle, textValue(row.Goal)), row.RepositoryID, row.PRURL}
	}
	return result, nil
}

func (a *App) Flags(ctx context.Context) (any, error) {
	var flags []FlagView
	var subjects map[string]flagSubject
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		var err error
		flags, err = executionFlags(tx, a.Clock().UTC(), "", nil)
		if err != nil {
			return err
		}
		subjects, err = flagSubjects(tx, flags)
		return err
	})
	if err != nil {
		return nil, err
	}
	return map[string]any{"flags": flags, "subjects": subjects}, nil
}

func (a *App) CurrentWriter(ctx context.Context, writerID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		current, err := scopedFlagContext(tx, now)
		if err != nil {
			return err
		}
		writer, err := writerRecord(tx, writerID)
		if err != nil {
			return err
		}
		binding, err := a.bindingWithContext(tx, writer, &current.admissionContext)
		if err != nil {
			return err
		}
		flags, err := executionFlags(tx, now, writer.ExecutionID, &current)
		if err != nil {
			return err
		}
		receipts, err := checkInReceipts(tx, writer.ItemID)
		if err != nil {
			return err
		}
		merge, err := tx.LatestMergeRequest(writer.ExecutionID)
		if err != nil {
			return err
		}
		result = struct {
			writerBinding
			Flags           []FlagView       `json:"flags"`
			CheckInReceipts []checkInReceipt `json:"check_in_receipts"`
			// MergeRequest is the latest request for the host to merge, with its outcome.
			MergeRequest *storage.MergeRequest `json:"merge_request,omitempty"`
		}{binding, flags, receipts, merge}
		return nil
	})
	return result, err
}
