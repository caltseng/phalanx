package application

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
	"regexp"
	"strings"
)

var displayedSHA = regexp.MustCompile(`^[0-9a-f]{7,64}$`)

func appliedSHA(details map[string]any) *string {
	values := []any{details["candidate"], details["prevalidated_candidate"], details["reviewed_candidate"]}
	if pull, ok := contract.ObjectValues(details["pull"]); ok {
		values = append(values, pull["head_sha"])
	}
	for _, value := range values {
		if text, ok := value.(string); ok && displayedSHA.MatchString(text) {
			return &text
		}
	}
	return nil
}

func resultReason(details map[string]any) (*string, error) {
	parts := []string{}
	for _, field := range []string{"outcome", "issue"} {
		if value, exists := details[field]; exists && value != nil && value != "" {
			text, ok := value.(string)
			if !ok {
				return nil, errors.New("Result cause is not text")
			}
			parts = append(parts, reasonText(text, 40))
		}
	}
	checks := []string{}
	if value := details["local_checks"]; value != nil {
		entries, ok := value.([]any)
		if !ok {
			return nil, errors.New("Result local checks are not a list")
		}
		for _, entry := range entries {
			check, ok := contract.ObjectValues(entry)
			if !ok {
				return nil, errors.New("Result local check is not an object")
			}
			if check["outcome"] == "failed" {
				name, ok := check["name"].(string)
				if !ok {
					return nil, errors.New("Result local-check name is not text")
				}
				cause := ""
				if value := check["reason"]; value != nil && value != "" {
					reason, ok := value.(string)
					if !ok {
						return nil, errors.New("Result local-check reason is not text")
					}
					cause = ": " + reasonText(reason, 160)
				}
				checks = append(checks, "local check "+reasonText(name, 80)+" failed"+cause)
			}
		}
	}
	if len(checks) > 0 {
		parts = append(parts, reasonText(strings.Join(checks, "; "), 180))
	}
	if value := details["failure_reason"]; value != nil && value != "" {
		text, ok := value.(string)
		if !ok {
			return nil, errors.New("Result failure reason is not text")
		}
		parts = append(parts, reasonText(text, 140))
	}
	suffix := ""
	if sha := appliedSHA(details); sha != nil {
		if len(parts) > 0 {
			suffix = "; "
		}
		suffix += "at " + firstRunes(*sha, 12)
	}
	text := reasonText(strings.Join(parts, "; "), 400-len(suffix))
	if text == "" && suffix == "" {
		return nil, nil
	}
	result := text + suffix
	return &result, nil
}

func operatorTimelineEvent(row storage.OperatorEvent) (map[string]any, error) {
	var details map[string]any
	if present(row.Details) {
		value, _, err := contract.Decode([]byte(*row.Details))
		if err != nil {
			return nil, err
		}
		var ok bool
		details, ok = contract.ObjectValues(value)
		if !ok {
			return nil, errors.New("Timeline details are not an object")
		}
	}
	reason := row.Reason
	if row.Event == "result" && reason == nil {
		var err error
		reason, err = resultReason(details)
		if err != nil {
			return nil, err
		}
	}
	candidate := appliedSHA(details)
	if row.Event == "result" && details["outcome"] == "no_change" {
		evidence, ok := contract.ObjectValues(details["no_change"])
		if !ok {
			return nil, errors.New("No-change result is missing evidence")
		}
		base, _ := evidence["base_sha"].(string)
		text := "Verified no change at " + base + "; see the evidence report for candidates and checks."
		reason = &text
	}
	if row.Event == "independent_review" {
		head, _ := details["head"].(string)
		verdict, _ := details["verdict"].(string)
		reviewer, _ := details["reviewer_id"].(string)
		text := reasonText("Independent review "+verdict+" by "+reviewer, 400)
		reason, candidate = &text, &head
	}
	if row.Event == "host_merge" {
		head, _ := details["head"].(string)
		authorizedBy, _ := details["authorized_by"].(string)
		scope, _ := details["authorization_scope"].(string)
		text := reasonText("Host merged "+head+", authorized by "+authorizedBy+" ("+strings.ReplaceAll(scope, "_", " ")+")", 400)
		reason, candidate = &text, &head
	}
	return map[string]any{"version": row.Version, "event": row.Event, "created_at": row.CreatedAt,
		"attempt_id": row.AttemptID, "stage": row.Stage, "status": row.Status, "from_stage": row.FromStage,
		"reason": reason, "answered_by": row.AnsweredBy, "candidate": candidate, "pr_url": details["pr_url"]}, nil
}

func (a *App) OperatorTimeline(ctx context.Context, executionID string, request contract.OperatorQuery) (any, error) {
	scope := "timeline:" + executionID
	key, err := contract.DecodeCursor(request.Cursor, scope, []string{"version", "stamp"})
	if err != nil {
		return nil, &BadRequest{"Invalid cursor"}
	}
	var after *storage.OperatorEventCursor
	if key != nil {
		version, err := key[0].(json.Number).Int64()
		if err != nil {
			return nil, &BadRequest{"Invalid cursor"}
		}
		after = &storage.OperatorEventCursor{Version: version, Stamp: key[1].(string)}
	}
	var result any
	err = a.Store.Read(ctx, func(tx storage.Tx) error {
		execution, err := tx.OperatorExecution(executionID)
		if err == storage.ErrNotFound {
			return &Missing{"Execution not found"}
		}
		if err != nil {
			return err
		}
		previous, next, err := tx.OperatorRelatives(executionID)
		if err != nil {
			return err
		}
		links, err := tx.OperatorPrerequisites(executionID)
		if err != nil {
			return err
		}
		prerequisites := []map[string]any{}
		for _, link := range links {
			if link.Title == nil {
				return errors.New("Prerequisite title is missing")
			}
			prerequisites = append(prerequisites, map[string]any{"item_id": link.ItemID, "title": shortTitle(*link.Title, 80),
				"milestone": link.Milestone, "reason": link.Reason})
		}
		var question any
		if execution.Status == "waiting_for_input" {
			text, err := tx.OperatorQuestion(executionID, execution.Version)
			if err != nil {
				return err
			}
			if present(text) {
				question, _, err = contract.Decode([]byte(*text))
				if err != nil {
					return err
				}
			}
		}
		rows, err := tx.OperatorEvents(executionID, after, request.Limit+1)
		if err != nil {
			return err
		}
		var cursor *string
		if len(rows) > request.Limit {
			row := rows[request.Limit-1]
			value, err := contract.EncodeCursor(scope, []any{row.Version, row.CreatedAt})
			if err != nil {
				return err
			}
			cursor, rows = &value, rows[:request.Limit]
		}
		events := []map[string]any{}
		for _, row := range rows {
			event, err := operatorTimelineEvent(row)
			if err != nil {
				return err
			}
			events = append(events, event)
		}
		usage, err := usageProjection(tx, execution.ItemID, executionID)
		if err != nil {
			return err
		}
		now := a.Clock().UTC()
		current, err := operatorSnapshot(tx, now)
		if err != nil {
			return err
		}
		cancellations, err := operatorCancellations(tx, []storage.OperatorRow{execution})
		if err != nil {
			return err
		}
		if current.Titles, err = operatorDependencyTitles(tx, []storage.OperatorRow{execution}); err != nil {
			return err
		}
		item, err := operatorSummary(execution, now, current, cancellations[execution.ID])
		if err != nil {
			return err
		}
		brief, err := operatorBrief(tx, execution.ItemID)
		if err != nil {
			return err
		}
		item.OperatorBrief = brief
		result = map[string]any{"item": item, "usage": usage, "attempt": execution.StageOwner,
			"previous_execution_id": previous, "next_execution_id": next, "prerequisites": prerequisites,
			"question": question, "events": events, "next_cursor": cursor}
		return nil
	})
	return result, err
}
