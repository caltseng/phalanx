package application

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
	"net/url"
	"sort"
	"strings"
	"time"
)

func operatorValidator(tx storage.Tx, now time.Time, current operatorContext, request ConditionalRead, scouting map[string]any) (string, bool, error) {
	token, err := tx.OperatorChangeToken()
	if err != nil {
		return "", false, err
	}
	deadlines, err := tx.OperatorDeadlines(now.UnixMicro()/1000, timestamp(now.Add(-writerLaunchDelay)), timestamp(now.Add(-24*time.Hour)), current.Pickup.Cutoff)
	if err != nil {
		return "", false, err
	}
	holds := make([]string, 0, len(current.Pickup.Holds))
	for id := range current.Pickup.Holds {
		holds = append(holds, id)
	}
	sort.Strings(holds)
	sessions := make([][3]string, 0, len(current.Sessions))
	for key, availability := range current.Sessions {
		sessions = append(sessions, [3]string{key.runtime, key.id, availability})
	}
	sort.Slice(sessions, func(i, j int) bool {
		for field := range sessions[i] {
			if sessions[i][field] != sessions[j][field] {
				return sessions[i][field] < sessions[j][field]
			}
		}
		return false
	})
	// Captain liveness and active scoped pauses can change without a stored write.
	material, err := json.Marshal([]any{"operator-v2", token, request.Path, request.Query,
		[]any{deadlines.Retry, deadlines.Ready, deadlines.Launch, deadlines.Closed, deadlines.Building}, holds,
		sessions, current.Pickup.Captains, current.Pickup.StaleReady, scouting, current.Pickup.Capacity.PausedScopes})
	if err != nil {
		return "", false, err
	}
	tag := `W/"` + contract.Digest(string(material)) + `"`
	expected := strings.TrimPrefix(tag, "W/")
	for _, value := range strings.Split(request.IfNoneMatch, ",") {
		value = strings.TrimPrefix(strings.TrimSpace(value), "W/")
		if value == "*" || value == expected {
			return tag, true, nil
		}
	}
	return tag, false, nil
}

func operatorFilters(request contract.OperatorQuery) (map[string]string, storage.OperatorFilter, error) {
	if request.Kind != "closed" && request.PendingTerminalPR {
		return nil, storage.OperatorFilter{}, &BadRequest{"pending_terminal_pr applies only to closed executions"}
	}
	if request.Kind != "closed" && request.PendingReadyPR {
		return nil, storage.OperatorFilter{}, &BadRequest{"pending_ready_pr applies only to closed executions"}
	}
	if request.Kind != "closed" && request.ClosedView != "" {
		return nil, storage.OperatorFilter{}, &BadRequest{"closed_view applies only to closed executions"}
	}
	if request.Kind == "open" && (request.Outcome != nil || request.ClosedAfter != nil) {
		return nil, storage.OperatorFilter{}, &BadRequest{"outcome and closed_after apply only to closed executions"}
	}
	if request.Status != nil && Terminal(Status(*request.Status)) != (request.Kind == "closed") {
		return nil, storage.OperatorFilter{}, &BadRequest{"Status " + *request.Status + " is not a " + request.Kind + " status"}
	}
	filters := map[string]string{}
	names := []string{"repository", "label", "status", "stage", "outcome", "q"}
	values := []*string{request.Repository, request.Label, request.Status, request.Stage, request.Outcome, request.Query}
	for index, value := range values {
		if value != nil {
			filters[names[index]] = *value
		}
	}
	var closedAfter *string
	if request.ClosedAfter != nil {
		value := timestamp(request.ClosedAfter.UTC())
		closedAfter = &value
		filters["closed_after"] = value
	}
	if request.PendingTerminalPR {
		filters["pending_terminal_pr"] = "true"
	}
	if request.PendingReadyPR {
		filters["pending_ready_pr"] = "true"
	}
	if request.ClosedView != "" {
		filters["closed_view"] = request.ClosedView
	}
	if request.DeploymentCheck != nil {
		filters["check_name"] = *request.DeploymentCheck
		filters["base_branch"] = *request.DeploymentBranch
	}

	return filters, storage.OperatorFilter{
		Repository: request.Repository, Label: request.Label, Status: request.Status,
		Stage: request.Stage, Outcome: request.Outcome, Query: request.Query,
		ClosedAfter: closedAfter, PendingTerminalPR: request.PendingTerminalPR,
		PendingReadyPR: request.PendingReadyPR, ClosedView: request.ClosedView,
		DeploymentCheck: request.DeploymentCheck, DeploymentBranch: request.DeploymentBranch,
	}, nil
}

func openOperatorKey(row storage.OperatorRow) *storage.OperatorCursor {
	rank := int64(1)
	if row.Status == "waiting_for_input" || row.FinalizationStalled {
		rank = 0
	}
	return &storage.OperatorCursor{Rank: &rank, Stamp: row.CreatedAt, ID: row.ID}
}

func closedOperatorKey(row storage.OperatorRow) *storage.OperatorCursor {
	return &storage.OperatorCursor{Stamp: row.UpdatedAt, ID: row.ID}
}

// operatorCursor types a key validated by contract.DecodeCursor as
// [rank,] stamp, id.
func operatorCursor(key []any) (*storage.OperatorCursor, error) {
	if key == nil {
		return nil, nil
	}
	result := &storage.OperatorCursor{}
	if len(key) == 3 {
		rank, err := key[0].(json.Number).Int64()
		if err != nil {
			return nil, err
		}
		result.Rank, key = &rank, key[1:]
	}
	result.Stamp, result.ID = key[0].(string), key[1].(string)
	return result, nil
}

func operatorCursorKey(cursor storage.OperatorCursor) []any {
	if cursor.Rank != nil {
		return []any{*cursor.Rank, cursor.Stamp, cursor.ID}
	}
	return []any{cursor.Stamp, cursor.ID}
}

const operatorCandidateLimit = 2000

func operatorPage(tx storage.Tx, request contract.OperatorQuery, after *storage.OperatorCursor, filters map[string]string,
	filter storage.OperatorFilter) ([]storage.OperatorRow, *storage.OperatorCursor, error) {
	page, key := tx.OperatorOpenPage, openOperatorKey
	if request.Kind != "open" {
		page, key = tx.OperatorClosedPage, closedOperatorKey
	}
	var last *storage.OperatorCursor
	fullWindow := false
	if len(filters) > 0 && !filter.PendingReadyPR && !filter.PendingTerminalPR && filter.DeploymentCheck == nil {
		var keys []storage.OperatorCursor
		var err error
		if request.Kind == "open" {
			keys, err = tx.OperatorOpenCandidates(after, operatorCandidateLimit)
		} else {
			var floor *string
			if value, exists := filters["closed_after"]; exists {
				floor = &value
			}
			keys, err = tx.OperatorClosedCandidates(after, floor, operatorCandidateLimit)
		}
		if err != nil || len(keys) == 0 {
			return nil, nil, err
		}
		last, fullWindow = &keys[len(keys)-1], len(keys) == operatorCandidateLimit
	}
	rows, err := page(after, last, request.Limit+1, filter)
	if err != nil {
		return nil, nil, err
	}
	if len(rows) > request.Limit {
		return rows[:request.Limit], key(rows[request.Limit-1]), nil
	}
	if fullWindow {
		return rows, last, nil
	}
	return rows, nil, nil
}

func (a *App) OperatorList(ctx context.Context, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	filters, filter, err := operatorFilters(request)
	if err != nil {
		return response, err
	}
	scope := request.Kind
	if len(filters) > 0 {
		values := url.Values{}
		for name, value := range filters {
			values.Set(name, value)
		}
		scope += ":" + contract.Digest(values.Encode())
	}
	shape := []string{"stamp", "id"}
	if request.Kind == "open" {
		shape = []string{"rank", "stamp", "id"}
	}
	key, err := contract.DecodeCursor(request.Cursor, scope, shape)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	after, err := operatorCursor(key)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		rows, next, err := operatorPage(tx, request, after, filters, filter)
		if err != nil {
			return err
		}
		cancellations, err := operatorCancellations(tx, rows)
		if err != nil {
			return err
		}
		if current.Titles, err = operatorDependencyTitles(tx, rows); err != nil {
			return err
		}
		var stranded map[string][]unmet
		if request.Kind == "open" && len(rows) > 0 {
			stranded, err = operatorStrandedDependencies(tx, rows)
			if err != nil {
				return err
			}
		}
		items := []OperatorSummary{}
		for _, row := range rows {
			item, err := operatorSummary(row, now, current, cancellations[row.ID])
			if err != nil {
				return err
			}
			item.StrandedDependencies = stranded[row.ItemID]
			items = append(items, item)
		}
		var cursor *string
		if next != nil {
			value, err := contract.EncodeCursor(scope, operatorCursorKey(*next))
			if err != nil {
				return err
			}
			cursor = &value
		}
		response.Body = map[string]any{"items": items, "next_cursor": cursor}
		return nil
	})
	return response, err
}

func operatorBrief(tx storage.Tx, itemID string) (*OperatorBrief, error) {
	criteria, links, err := tx.OperatorBrief(itemID)
	if err != nil {
		return nil, err
	}
	result := &OperatorBrief{}
	for _, field := range []struct {
		source *string
		target *any
	}{{criteria, &result.AcceptanceCriteria}, {links, &result.ContextLinks}} {
		var parsed any = []any{}
		if present(field.source) {
			parsed, _, err = contract.Decode([]byte(*field.source))
			if err != nil {
				return nil, err
			}
		}
		*field.target = parsed
	}
	return result, nil
}

func (a *App) OperatorItem(ctx context.Context, itemID string, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		if _, err := tx.Item(itemID); err == storage.ErrNotFound {
			return &Missing{"Item not found"}
		} else if err != nil {
			return err
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		row, err := tx.OperatorCurrentItem(itemID)
		if err != nil {
			return err
		}
		cancellations, err := operatorCancellations(tx, []storage.OperatorRow{row})
		if err != nil {
			return err
		}
		if current.Titles, err = operatorDependencyTitles(tx, []storage.OperatorRow{row}); err != nil {
			return err
		}
		item, err := operatorSummary(row, now, current, cancellations[row.ID])
		if err != nil {
			return err
		}
		brief, err := operatorBrief(tx, itemID)
		if err != nil {
			return err
		}
		item.OperatorBrief = brief
		response.Body = map[string]any{"item": item}
		return nil
	})
	return response, err
}

func outcomeCounts() map[string]int64 {
	return map[string]int64{"report_stored": 0, "no_change": 0, "draft_published": 0, "ready_for_check_in": 0, "checked_in": 0, "failed": 0, "cancelled": 0}
}

const captainlessPickupCursor = "captainless-pickup"

type captainlessPickupPage struct {
	count      int
	Flags      []FlagView `json:"flags"`
	NextCursor *string    `json:"next_cursor"`
}

func operatorCaptainlessPickup(tx storage.Tx, now time.Time, current pickupContext,
	limit int, after *storage.OperatorCursor) (captainlessPickupPage, error) {
	page := captainlessPickupPage{Flags: []FlagView{}}
	if len(current.Captains) > 0 || current.Capacity.Paused {
		return page, nil
	}
	var last []any
	visit := func(row storage.QueueProjection) (bool, error) {
		decision, err := pickupDecision(row, now, current)
		if err != nil {
			return false, err
		}
		if decision.Code != "no_captain" {
			return true, nil
		}
		if limit == 0 {
			page.count++
			return true, nil
		}
		if len(page.Flags) == limit {
			cursor, err := contract.EncodeCursor(captainlessPickupCursor, last)
			if err != nil {
				return false, err
			}
			page.NextCursor = &cursor
			return false, nil
		}
		ready := timestamp(time.UnixMilli(*row.ReadySince).UTC())
		page.Flags = append(page.Flags, serverFlag("pickup_blocked", *decision.Reason, decision.Trigger,
			ready, contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ID}, true))
		last = []any{row.CreatedAt, row.ID}
		return true, nil
	}
	var err error
	if limit == 0 {
		err = tx.VisitOverdueQueue(now.UnixMilli(), visit)
	} else {
		err = tx.VisitOperatorReadyQueue(now.UnixMilli(), after, visit)
	}
	return page, err
}

func (a *App) OperatorOverview(ctx context.Context, condition ConditionalRead) (OperatorResponse, error) {
	return a.operatorOverview(ctx, contract.OperatorQuery{}, condition)
}

func (a *App) OperatorPickupLinks(ctx context.Context, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	return a.operatorOverview(ctx, request, condition)
}

func (a *App) operatorOverview(ctx context.Context, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	key, err := contract.DecodeCursor(request.Cursor, captainlessPickupCursor, []string{"stamp", "id"})
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	after, err := operatorCursor(key)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		scouting, err := scoutStatus(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, scouting)
		if err != nil || response.NotModified {
			return err
		}
		waiting, err := operatorCaptainlessPickup(tx, now, current.Pickup, request.Limit, after)
		if err != nil {
			return err
		}
		if request.Limit > 0 {
			response.Body = waiting
			return nil
		}
		open, err := tx.OperatorOpenCounts()
		if err != nil {
			return err
		}
		closures, err := tx.OperatorClosedCounts(timestamp(now.Add(-24 * time.Hour)))
		if err != nil {
			return err
		}
		oldest, err := tx.OperatorOldestQueue(now.UnixMicro() / 1000)
		if err != nil {
			return err
		}
		_, explicit, err := scoutSettings(tx)
		if err != nil {
			return err
		}
		scope, err := scoutScope(tx, explicit, timestamp(now))
		if err != nil {
			return err
		}
		scopeJSON, err := contract.Canonical(scope)
		if err != nil {
			return err
		}
		needs, err := tx.ScoutNeedsOwner(scopeJSON, 100)
		if err != nil {
			return err
		}
		sections := map[string]int64{"needs_you": 0, "running": 0, "waiting_on_checks": 0, "queued": 0, "blocked": 0}
		for _, row := range open {
			name := ""
			switch row.Status {
			case "queued":
				name = "queued"
				if row.Blocked {
					name = "blocked"
				}
			case "running":
				name = "running"
			case "waiting_for_input":
				name = "needs_you"
			case "waiting_for_external":
				name = "waiting_on_checks"
				if row.FinalizationStalled {
					name = "needs_you"
				}
			default:
				return errors.New("Unsupported open execution status")
			}
			sections[name] += row.Count
		}
		closed := outcomeCounts()
		for name, count := range closures {
			closed[name] = count
		}
		for _, name := range []string{"report_stored", "no_change", "draft_published", "ready_for_check_in", "checked_in"} {
			sections["delivered_24h"] += closed[name]
		}
		counts, ok := scouting["counts"].(map[string]int64)
		if !ok {
			return errors.New("Scout counts are not numeric")
		}
		sections["needs_you"] += counts["needs_owner"]
		var oldestStamp *string
		var age *int64
		if oldest != nil {
			moment := time.UnixMilli(*oldest).UTC()
			if moment.Year() < 1 || moment.Year() > 9999 {
				return errors.New("Queued time is outside datetime range")
			}
			stamp := timestamp(moment)
			oldestStamp = &stamp
			value := max(int64(0), (now.UnixMicro()/1000-*oldest)/1000)
			age = &value
		}
		response.Body = map[string]any{"issue_scout": scouting, "issue_scout_needs_owner": needs,
			"captainless_pickup": waiting.count,
			"generated_at":       timestamp(now), "sections": sections, "closed_24h": closed,
			"dispatch": map[string]any{"paused": current.Pickup.Capacity.Paused,
				"paused_scopes": current.Pickup.Capacity.PausedScopes},
			"oldest_queued_since": oldestStamp, "oldest_queued_age_seconds": age}
		return nil
	})
	return response, err
}

func (a *App) OperatorGroup(ctx context.Context, label string, request contract.OperatorQuery, condition ConditionalRead) (OperatorResponse, error) {
	var response OperatorResponse
	scope := "group:" + label
	key, err := contract.DecodeCursor(request.Cursor, scope, []string{"stamp", "item_id"})
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	after, err := operatorCursor(key)
	if err != nil {
		return response, &BadRequest{"Invalid cursor"}
	}
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		exists, err := tx.OperatorGroupExists(label)
		if err != nil {
			return err
		}
		if !exists {
			return &Missing{"No work items have this label"}
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		response.ETag, response.NotModified, err = operatorValidator(tx, now, current, condition, nil)
		if err != nil || response.NotModified {
			return err
		}
		rows, err := tx.OperatorGroup(label, after, request.Limit+1)
		if err != nil {
			return err
		}
		var cursor *string
		if len(rows) > request.Limit {
			row := rows[request.Limit-1]
			value, err := contract.EncodeCursor(scope, []any{row.ItemCreatedAt, row.ItemID})
			if err != nil {
				return err
			}
			cursor, rows = &value, rows[:request.Limit]
		}
		closed, open, unknown := outcomeCounts(), int64(0), int64(0)
		var first, lastClosed, oldestOpen *string
		items := []OperatorSummary{}
		var sizes [2][]json.Number
		cancellations, err := operatorCancellations(tx, rows)
		if err != nil {
			return err
		}
		if current.Titles, err = operatorDependencyTitles(tx, rows); err != nil {
			return err
		}
		for _, row := range rows {
			item, err := operatorSummary(row, now, current, cancellations[row.ID])
			if err != nil {
				return err
			}
			items = append(items, item)
			if item.Outcome != nil {
				closed[*item.Outcome]++
			}
			if first == nil || row.ItemCreatedAt < *first {
				value := row.ItemCreatedAt
				first = &value
			}
			if Terminal(Status(row.Status)) {
				if lastClosed == nil || row.UpdatedAt > *lastClosed {
					value := row.UpdatedAt
					lastClosed = &value
				}
			} else {
				open++
				if oldestOpen == nil || row.CreatedAt < *oldestOpen {
					value := row.CreatedAt
					oldestOpen = &value
				}
			}
			if row.PRURL != nil && (row.PRAdditions == nil || row.PRDeletions == nil) {
				unknown++
			}
			for field, value := range []*storage.Number{row.PRAdditions, row.PRDeletions} {
				if value != nil {
					sizes[field] = append(sizes[field], json.Number(*value))
				}
			}
		}
		var totals [2]any
		for field, numbers := range sizes {
			totals[field], err = contract.SumNumbers(numbers)
			if err != nil {
				return err
			}
		}
		response.Body = map[string]any{"label": label, "items": items, "next_cursor": cursor,
			"rollup": map[string]any{"scope": "page", "items": len(rows), "open": open, "additions": totals[0], "deletions": totals[1],
				"size_unknown_count": unknown, "first_created_at": first, "last_closed_at": lastClosed,
				"oldest_open_since": oldestOpen, "outcomes": closed}}
		return nil
	})
	return response, err
}
