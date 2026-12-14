package contract

import (
	"encoding/json"
	"fmt"
	"math/big"
	"strings"
)

type Pickup struct {
	Repositories               map[string]*string `json:"repositories"`
	CharterRepositories        *[]string          `json:"charter_repositories,omitempty"`
	VerifiedRecoveryExecutions []string           `json:"verified_recovery_executions,omitempty"`
	// Runtime and Account identify the Captain's provider scope for scoped dispatch pauses.
	Runtime *string `json:"runtime,omitempty"`
	Account *string `json:"account,omitempty"`
	// MachineName is the short hostname advertised by the Captain for display.
	MachineName *string `json:"machine_name,omitempty"`
}

type CaptainRegistration struct {
	SessionRef      string  `json:"session_ref"`
	CharterRevision string  `json:"charter_revision"`
	ParentID        *string `json:"parent_id"`
	Pickup          Pickup  `json:"pickup"`
}

type NativeSession struct {
	ID           string  `json:"id"`
	Name         string  `json:"name"`
	WriterNonce  *string `json:"writer_nonce,omitempty"`
	Availability *string `json:"availability,omitempty"`
	Runtime      *string `json:"runtime,omitempty"`
	// Aliases are other identifiers the reporting runtime's own session lookup resolved to this session.
	Aliases []string `json:"aliases,omitempty"`
}

type CaptainHeartbeat struct {
	CharterRevision string
	WakeCount       json.Number
	CompactionCount *json.Number
	State           string
	Focus           []string
	Sessions        []NativeSession
	HandoffNote     *string
	Pickup          *Pickup
	NextWakeSeconds *json.Number
}

type CaptainBriefingRequest struct {
	ExpectedRevision   json.Number
	AuthorityRevision  string
	SnapshotDigest     string
	SnapshotJSON       string
	PayloadJSON        string
	FullReconciliation bool
	ReconcilePending   bool
}

type CaptainBriefingAck struct {
	Revision       json.Number
	SnapshotDigest string
}

// MaxCaptainWakeSeconds caps a declared idle backoff at one wake every two hours.
const MaxCaptainWakeSeconds = 7200

type CaptainAction struct {
	CaptainID string `json:"captain_id"`
	Action    string `json:"action"`
	Reason    string `json:"reason"`
}

type Reinforcement struct {
	Interval json.Number
}

type CaptainRemoval struct {
	SessionRef          string    `json:"session_ref"`
	Runtime             string    `json:"runtime"`
	SessionID           string    `json:"session_id"`
	ExpectedHeartbeatAt string    `json:"expected_heartbeat_at"`
	ObservedAt          Timestamp `json:"observed_at"`
	Outcome             string    `json:"outcome"`
	Evidence            string    `json:"evidence"`
}

func ValidateCaptainRemoval(value any, keys []string) (CaptainRemoval, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainRemoval{}, modelIssue(prefix)
	}
	v := validator{}
	result := CaptainRemoval{}
	for _, field := range []struct {
		name string
		dest *string
	}{
		{"session_ref", &result.SessionRef}, {"runtime", &result.Runtime},
		{"session_id", &result.SessionID}, {"expected_heartbeat_at", &result.ExpectedHeartbeatAt},
		{"evidence", &result.Evidence},
	} {
		if value, exists := v.required(body, field.name, prefix); exists {
			*field.dest = v.text(value, location(prefix, field.name), true, 1, 16000, nil)
		}
	}
	if value, exists := v.required(body, "observed_at", prefix); exists {
		result.ObservedAt = v.timestamp(value, location(prefix, "observed_at"))
	}
	if value, exists := v.required(body, "outcome", prefix); exists {
		result.Outcome = v.choice(value, location(prefix, "outcome"), []string{"archived", "deleted", "not_found"})
	}
	v.extras(keys, []string{"session_ref", "runtime", "session_id", "expected_heartbeat_at", "observed_at", "outcome", "evidence"}, prefix)
	return result, v.issues
}

func (v *validator) pickup(value any, prefix []any) Pickup {
	result := Pickup{Repositories: map[string]*string{}}
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(prefix)...)
		return result
	}
	if input, exists := body["repositories"]; exists {
		entries, ok := object(input)
		at := location(prefix, "repositories")
		if !ok {
			v.issue("Input should be a valid dictionary", at)
		} else {
			start := len(v.issues)
			for _, key := range ObjectKeys(input) {
				v.text(key, location(location(at, key), "[key]"), false, 0, 0, identifier)
				var text *string
				if entries[key] != nil {
					value := v.text(entries[key], location(at, key), true, 1, 16000, nil)
					text = &value
				}
				result.Repositories[key] = text
			}
			if len(v.issues) == start && len(entries) > 100 {
				v.issue(fmt.Sprintf("Dictionary should have at most 100 items after validation, not %d", len(entries)),
					at)
			}
		}
	}
	for _, field := range []struct {
		name string
		dest **string
	}{{"runtime", &result.Runtime}, {"account", &result.Account}} {
		if value, exists := body[field.name]; exists && value != nil {
			text := v.text(value, location(prefix, field.name), true, 1, 200, nil)
			*field.dest = &text
		}
	}
	if value, exists := body["machine_name"]; exists && value != nil {
		at := location(prefix, "machine_name")
		name := v.text(value, at, true, 1, 63, nil)
		if strings.Contains(name, ".") {
			v.issue("Input should be a short hostname without a domain", at)
		}
		result.MachineName = &name
	}
	if input, exists := body["charter_repositories"]; exists {
		at := location(prefix, "charter_repositories")
		entries, ok := input.([]any)
		if !ok {
			v.issue("Input should be a valid list", at)
		} else {
			repositories := make([]string, 0, len(entries))
			for index, entry := range entries {
				repositories = append(repositories, v.text(entry, location(at, index), false, 0, 0, identifier))
			}
			result.CharterRepositories = &repositories
		}
	}
	if input, exists := body["verified_recovery_executions"]; exists {
		at := location(prefix, "verified_recovery_executions")
		entries, ok := input.([]any)
		if !ok {
			v.issue("Input should be a valid list", at)
		} else {
			for index, entry := range entries {
				result.VerifiedRecoveryExecutions = append(result.VerifiedRecoveryExecutions,
					v.text(entry, location(at, index), false, 0, 0, identifier))
			}
		}
	}
	v.extras(ObjectKeys(value), []string{"repositories", "charter_repositories", "verified_recovery_executions", "runtime", "account", "machine_name"}, prefix)
	return result
}

func ValidateCaptainRegistration(value any, keys []string) (CaptainRegistration, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainRegistration{}, modelIssue(prefix)
	}
	v := validator{}
	result := CaptainRegistration{Pickup: Pickup{Repositories: map[string]*string{}}}
	if value, exists := v.required(body, "session_ref", prefix); exists {
		result.SessionRef = v.text(value, location(prefix, "session_ref"), true, 1, 16000, nil)
	}
	if value, exists := v.required(body, "charter_revision", prefix); exists {
		result.CharterRevision = v.text(value, location(prefix, "charter_revision"), true, 1, 200, nil)
	}
	if value, exists := body["parent_id"]; exists && value != nil {
		text := v.text(value, location(prefix, "parent_id"), false, 0, 0, identifier)
		result.ParentID = &text
	}
	if value, exists := body["pickup"]; exists {
		result.Pickup = v.pickup(value, location(prefix, "pickup"))
	}
	v.extras(keys, []string{"session_ref", "charter_revision", "parent_id", "pickup"}, prefix)
	return result, v.issues
}

func (v *validator) nativeSession(value any, at []any) NativeSession {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return NativeSession{}
	}
	result := NativeSession{}
	if value, exists := v.required(body, "id", at); exists {
		result.ID = v.text(value, location(at, "id"), true, 1, 200, nil)
	}
	if value, exists := v.required(body, "name", at); exists {
		result.Name = v.text(value, location(at, "name"), true, 1, 200, nil)
	}
	if value, exists := body["writer_nonce"]; exists && value != nil {
		text := v.text(value, location(at, "writer_nonce"), true, 1, 200, nil)
		result.WriterNonce = &text
	}
	if value, exists := body["availability"]; exists && value != nil {
		text := v.choice(value, location(at, "availability"), []string{"present", "missing", "deleted"})
		result.Availability = &text
	}
	if value, exists := body["runtime"]; exists && value != nil {
		text := v.text(value, location(at, "runtime"), true, 1, 200, nil)
		result.Runtime = &text
	}
	if value, exists := body["aliases"]; exists && value != nil {
		list := location(at, "aliases")
		values, ok := value.([]any)
		if !ok {
			v.issue("Input should be a valid list", list)
		} else {
			start := len(v.issues)
			for index, entry := range values {
				before := len(v.issues)
				alias := v.text(entry, location(list, index), true, 1, 200, nil)
				if alias == result.ID && len(v.issues) == before {
					v.issue("Alias should differ from the session id", location(list, index))
				}
				result.Aliases = append(result.Aliases, alias)
			}
			if len(v.issues) == start && len(values) > 10 {
				v.tooLong(list, 10, len(values))
			}
		}
	}
	v.extras(ObjectKeys(value), []string{"id", "name", "writer_nonce", "availability", "runtime", "aliases"}, at)
	return result
}

func ValidateCaptainHeartbeat(value any, keys []string) (CaptainHeartbeat, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainHeartbeat{}, modelIssue(prefix)
	}
	v := validator{}
	result := CaptainHeartbeat{Focus: []string{}, Sessions: []NativeSession{}}
	if value, exists := v.required(body, "charter_revision", prefix); exists {
		result.CharterRevision = v.text(value, location(prefix, "charter_revision"), true, 1, 200, nil)
	}
	if value, exists := v.required(body, "wake_count", prefix); exists {
		result.WakeCount = v.strictInteger(value, location(prefix, "wake_count"), 0)
	}
	if value, exists := body["compaction_count"]; exists && value != nil {
		number := v.safeInteger(value, location(prefix, "compaction_count"), 0)
		result.CompactionCount = &number
	}
	if value, exists := v.required(body, "state", prefix); exists {
		result.State = v.choice(value, location(prefix, "state"), []string{"active", "ending", "ended"})
	}
	if value, exists := body["focus"]; exists {
		at := location(prefix, "focus")
		values, ok := value.([]any)
		if !ok {
			v.issue("Input should be a valid list", at)
		} else {
			start := len(v.issues)
			for index, entry := range values {
				result.Focus = append(result.Focus, v.text(entry, location(at, index), false, 0, 0, identifier))
			}
			if len(v.issues) == start && len(values) > 100 {
				v.tooLong(at, 100, len(values))
			}
		}
	}
	if value, exists := body["sessions"]; exists {
		at := location(prefix, "sessions")
		values, ok := value.([]any)
		if !ok {
			v.issue("Input should be a valid list", at)
		} else {
			start := len(v.issues)
			for index, entry := range values {
				result.Sessions = append(result.Sessions, v.nativeSession(entry, location(at, index)))
			}
			if len(v.issues) == start && len(values) > 500 {
				v.tooLong(at, 500, len(values))
			}
		}
	}
	result.HandoffNote = v.optionalText(body, "handoff_note", prefix)
	if value, exists := body["pickup"]; exists && value != nil {
		pickup := v.pickup(value, location(prefix, "pickup"))
		result.Pickup = &pickup
	}
	if value, exists := body["next_wake_seconds"]; exists && value != nil {
		at := location(prefix, "next_wake_seconds")
		number := v.strictInteger(value, at, 1)
		if integer, ok := new(big.Int).SetString(string(number), 10); ok && integer.Cmp(big.NewInt(MaxCaptainWakeSeconds)) > 0 {
			v.issue(fmt.Sprintf("Input should be less than or equal to %d", MaxCaptainWakeSeconds), at)
		}
		result.NextWakeSeconds = &number
	}
	v.extras(keys, []string{"charter_revision", "wake_count", "compaction_count", "state", "focus", "sessions", "handoff_note", "pickup", "next_wake_seconds"}, prefix)
	return result, v.issues
}

func ValidateCaptainBriefing(value any, keys []string) (CaptainBriefingRequest, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainBriefingRequest{}, modelIssue(prefix)
	}
	v, result := validator{}, CaptainBriefingRequest{}
	if value, exists := v.required(body, "expected_revision", prefix); exists {
		result.ExpectedRevision = v.safeInteger(value, location(prefix, "expected_revision"), 0)
	}
	if value, exists := v.required(body, "authority_revision", prefix); exists {
		result.AuthorityRevision = v.text(value, location(prefix, "authority_revision"), true, 1, 200, nil)
	}
	if value, exists := body["snapshot_digest"]; exists {
		result.SnapshotDigest = v.text(value, location(prefix, "snapshot_digest"), true, 64, 64, nil)
	}
	for _, field := range []struct {
		name string
		dest *string
	}{
		{"snapshot", &result.SnapshotJSON}, {"payload", &result.PayloadJSON},
	} {
		value, exists := v.required(body, field.name, prefix)
		if !exists {
			continue
		}
		if _, ok := object(value); !ok {
			v.issue("Input should be a valid dictionary", location(prefix, field.name))
			continue
		}
		encoded, err := Canonical(value)
		if err != nil {
			v.issue("Input should be valid JSON", location(prefix, field.name))
			continue
		}
		if len(encoded) > 1<<20 {
			v.tooLong(location(prefix, field.name), 1<<20, len(encoded))
			continue
		}
		*field.dest = string(encoded)
	}
	if value, exists := v.required(body, "full_reconciliation", prefix); exists {
		result.FullReconciliation = v.boolean(value, location(prefix, "full_reconciliation"), true)
	}
	if value, exists := body["reconcile_pending"]; exists {
		result.ReconcilePending = v.boolean(value, location(prefix, "reconcile_pending"), true)
	}
	v.extras(keys, []string{"expected_revision", "authority_revision", "snapshot_digest", "snapshot", "payload",
		"full_reconciliation", "reconcile_pending"}, prefix)
	return result, v.issues
}

func ValidateCaptainBriefingAck(value any, keys []string) (CaptainBriefingAck, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainBriefingAck{}, modelIssue(prefix)
	}
	v, result := validator{}, CaptainBriefingAck{}
	if value, exists := v.required(body, "revision", prefix); exists {
		result.Revision = v.safeInteger(value, location(prefix, "revision"), 1)
	}
	if value, exists := v.required(body, "snapshot_digest", prefix); exists {
		result.SnapshotDigest = v.text(value, location(prefix, "snapshot_digest"), true, 64, 64, nil)
	}
	v.extras(keys, []string{"revision", "snapshot_digest"}, prefix)
	return result, v.issues
}

func ValidateCaptainAction(value any, keys []string) (CaptainAction, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return CaptainAction{}, modelIssue(prefix)
	}
	v, result := validator{}, CaptainAction{}
	if value, exists := v.required(body, "captain_id", prefix); exists {
		result.CaptainID = v.text(value, location(prefix, "captain_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "action", prefix); exists {
		result.Action = v.text(value, location(prefix, "action"), true, 1, 200, nil)
	}
	if value, exists := v.required(body, "reason", prefix); exists {
		result.Reason = v.text(value, location(prefix, "reason"), true, 1, 16000, nil)
	}
	v.extras(keys, []string{"captain_id", "action", "reason"}, prefix)
	return result, v.issues
}

func ValidateReinforcement(value any, keys []string) (Reinforcement, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return Reinforcement{}, modelIssue(prefix)
	}
	v, result := validator{}, Reinforcement{}
	if value, exists := v.required(body, "interval", prefix); exists {
		result.Interval = v.strictInteger(value, location(prefix, "interval"), 1)
	}
	v.extras(keys, []string{"interval"}, prefix)
	return result, v.issues
}
