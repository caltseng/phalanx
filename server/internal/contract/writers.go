package contract

import (
	"encoding/json"
	"math"
	"math/big"
	"strconv"
	"strings"
)

const NoncePattern = `^[A-Za-z0-9_-]{16,100}$`
const URLPattern = `^[a-z][a-z0-9+.-]{0,31}://\S{1,2000}$`
const SHAPattern = `^[0-9a-f]{40}$`

type WriterRegistration struct {
	ExpectedVersion       json.Number `json:"expected_version"`
	CaptainID             string      `json:"captain_id"`
	Runtime               string      `json:"runtime"`
	Nonce                 string      `json:"nonce"`
	TokenDigest           string      `json:"token_digest"`
	Replaces              *string     `json:"replaces"`
	ReplacedStopped       bool        `json:"replaced_stopped"`
	ReviewCharterRevision *string     `json:"independent_review_charter_revision,omitempty"`
}

type WriterUpdate struct {
	CaptainID  string  `json:"captain_id"`
	WriterID   string  `json:"writer_id"`
	SessionID  *string `json:"session_id"`
	SessionURL *string `json:"session_url"`
	State      *string `json:"state"`
	Abandon    bool    `json:"abandon"`
}

type WriterWithdrawal struct {
	CaptainID  string      `json:"captain_id"`
	WriterID   string      `json:"writer_id"`
	Reason     string      `json:"reason"`
	Stopped    bool        `json:"stopped"`
	Exhaustion *Exhaustion `json:"exhaustion,omitempty"`
}

type WriterProgress struct {
	Note *string `json:"note"`
}

type WriterCapacity struct {
	Phase            string      `json:"phase"`
	ExpectedRevision json.Number `json:"expected_revision"`
	HandoffHead      *string     `json:"handoff_head"`
}

type ReviewHead struct {
	ExpectedVersion json.Number `json:"expected_version"`
	PRURL           string      `json:"pr_url"`
	Head            string      `json:"head"`
}

type WriterReview struct {
	ReviewHead
	ReviewerType string `json:"reviewer_type"`
	ReviewerID   string `json:"reviewer_id"`
	Independent  bool   `json:"independent"`
	Verdict      string `json:"verdict"`
	Scope        string `json:"scope"`
	Source       string `json:"source"`
}

type WriterPreMerge struct {
	ReviewHead
	RequireReview bool `json:"require_review"`
	Auto          bool `json:"auto"`
}

func (v *validator) reviewHead(body map[string]any, at []any) ReviewHead {
	var result ReviewHead
	if x, ok := v.required(body, "expected_version", at); ok {
		result.ExpectedVersion = v.strictInteger(x, location(at, "expected_version"), 1)
	}
	if x, ok := v.required(body, "pr_url", at); ok {
		result.PRURL = v.text(x, location(at, "pr_url"), false, 0, 0, pullURL)
	}
	if x, ok := v.required(body, "head", at); ok {
		result.Head = v.text(x, location(at, "head"), false, 0, 0, sha)
	}
	return result
}

func ValidateWriterReview(value any, keys []string) (WriterReview, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return WriterReview{}, modelIssue(at)
	}
	v := validator{}
	result := WriterReview{ReviewHead: v.reviewHead(body, at)}
	if x, ok := v.required(body, "reviewer_type", at); ok {
		result.ReviewerType = v.choice(x, location(at, "reviewer_type"), []string{"agent", "human"})
	}
	if x, ok := v.required(body, "independent", at); ok {
		result.Independent = v.boolean(x, location(at, "independent"), true)
	}
	if x, ok := v.required(body, "verdict", at); ok {
		result.Verdict = v.choice(x, location(at, "verdict"), []string{"APPROVE", "CHANGES_REQUIRED", "INCONCLUSIVE"})
	}
	for _, field := range []struct {
		name string
		dest *string
	}{{"reviewer_id", &result.ReviewerID}, {"scope", &result.Scope}, {"source", &result.Source}} {
		if x, ok := v.required(body, field.name, at); ok {
			*field.dest = v.text(x, location(at, field.name), true, 1, 2000, nil)
		}
	}
	v.extras(keys, []string{"expected_version", "pr_url", "head", "reviewer_type", "reviewer_id", "independent", "verdict", "scope", "source"}, at)
	return result, v.issues
}

func ValidateWriterPreMerge(value any, keys []string) (WriterPreMerge, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return WriterPreMerge{}, modelIssue(at)
	}
	v := validator{}
	result := WriterPreMerge{ReviewHead: v.reviewHead(body, at)}
	if x, ok := body["require_review"]; ok {
		result.RequireReview = v.boolean(x, location(at, "require_review"), true)
	}
	if x, ok := body["auto"]; ok {
		result.Auto = v.boolean(x, location(at, "auto"), true)
	}
	v.extras(keys, []string{"expected_version", "pr_url", "head", "require_review", "auto"}, at)
	return result, v.issues
}

func (v *validator) boolean(value any, loc []any, strict bool) bool {
	if result, ok := value.(bool); ok {
		return result
	}
	kind := "bool_type"
	if !strict {
		switch input := value.(type) {
		case string:
			switch strings.ToLower(input) {
			case "1", "true", "t", "yes", "y", "on":
				return true
			case "0", "false", "f", "no", "n", "off":
				return false
			}
			kind = "bool_parsing"
		case json.Number:
			if strings.ContainsAny(string(input), ".eE") || input == "NaN" || input == "Infinity" || input == "-Infinity" {
				n, err := strconv.ParseFloat(string(input), 64)
				if err == nil && !math.IsNaN(n) && !math.IsInf(n, 0) && math.Trunc(n) == n && n >= -9223372036854775808.0 && n < 9223372036854775808.0 {
					if n == 0 || n == 1 {
						return n == 1
					}
					kind = "bool_parsing"
				}
			} else if integer, ok := new(big.Int).SetString(string(input), 10); ok && integer.IsInt64() {
				n := integer.Int64()
				if n == 0 || n == 1 {
					return n == 1
				}
				kind = "bool_parsing"
			}
		}
	}
	message := "Input should be a valid boolean"
	if kind == "bool_parsing" {
		message += ", unable to interpret input"
	}
	v.issue(message, loc)
	return false
}

func ValidateWriterRegistration(value any, keys []string) (WriterRegistration, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterRegistration{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterRegistration{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, ok := v.required(body, "captain_id", prefix); ok {
		result.CaptainID = v.text(x, location(prefix, "captain_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "runtime", prefix); ok {
		result.Runtime = v.text(x, location(prefix, "runtime"), true, 1, 200, nil)
	}
	if x, ok := v.required(body, "nonce", prefix); ok {
		result.Nonce = v.text(x, location(prefix, "nonce"), false, 0, 0, nonce)
	}
	if x, ok := v.required(body, "token_digest", prefix); ok {
		result.TokenDigest = v.text(x, location(prefix, "token_digest"), false, 0, 0, revision)
	}
	if x, ok := body["replaces"]; ok && x != nil {
		text := v.text(x, location(prefix, "replaces"), false, 0, 0, identifier)
		result.Replaces = &text
	}
	if x, ok := body["replaced_stopped"]; ok {
		result.ReplacedStopped = v.boolean(x, location(prefix, "replaced_stopped"), false)
	}
	result.ReviewCharterRevision = v.optionalPattern(body, "independent_review_charter_revision", prefix, revision)
	v.extras(keys, []string{"expected_version", "captain_id", "runtime", "nonce", "token_digest", "replaces", "replaced_stopped", "independent_review_charter_revision"}, prefix)
	return result, v.issues
}

func ValidateWriterUpdate(value any, keys []string) (WriterUpdate, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterUpdate{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterUpdate{}
	if x, ok := v.required(body, "captain_id", prefix); ok {
		result.CaptainID = v.text(x, location(prefix, "captain_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "writer_id", prefix); ok {
		result.WriterID = v.text(x, location(prefix, "writer_id"), false, 0, 0, identifier)
	}
	if x, ok := body["session_id"]; ok && x != nil {
		text := v.text(x, location(prefix, "session_id"), true, 1, 200, nil)
		result.SessionID = &text
	}
	if x, ok := body["session_url"]; ok && x != nil {
		text := v.text(x, location(prefix, "session_url"), false, 0, 0, urlText)
		result.SessionURL = &text
	}
	if x, ok := body["state"]; ok && x != nil {
		text := v.choice(x, location(prefix, "state"), []string{"busy", "idle", "stopped", "error"})
		result.State = &text
	}
	if x, ok := body["abandon"]; ok {
		result.Abandon = v.boolean(x, location(prefix, "abandon"), false)
	}
	v.extras(keys, []string{"captain_id", "writer_id", "session_id", "session_url", "state", "abandon"}, prefix)
	return result, v.issues
}

func ValidateWriterWithdrawal(value any, keys []string) (WriterWithdrawal, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterWithdrawal{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterWithdrawal{}
	if x, ok := v.required(body, "captain_id", prefix); ok {
		result.CaptainID = v.text(x, location(prefix, "captain_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "writer_id", prefix); ok {
		result.WriterID = v.text(x, location(prefix, "writer_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "reason", prefix); ok {
		result.Reason = v.text(x, location(prefix, "reason"), true, 1, 16000, nil)
	}
	if x, ok := body["stopped"]; ok {
		result.Stopped = v.boolean(x, location(prefix, "stopped"), false)
	}
	if x, ok := body["exhaustion"]; ok && x != nil {
		result.Exhaustion = v.exhaustion(x, location(prefix, "exhaustion"))
	}
	v.extras(keys, []string{"captain_id", "writer_id", "reason", "stopped", "exhaustion"}, prefix)
	if len(v.issues) == 0 && result.Exhaustion != nil && !result.Stopped {
		v.issue("Value error, Reporting provider exhaustion requires attesting that the writer session is stopped", prefix)
	}
	return result, v.issues
}

func ValidateWriterProgress(value any, keys []string) (WriterProgress, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterProgress{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterProgress{}
	if x, ok := body["note"]; ok && x != nil {
		text := v.text(x, location(prefix, "note"), true, 1, 16000, nil)
		result.Note = &text
	}
	v.extras(keys, []string{"note"}, prefix)
	return result, v.issues
}

func ValidateWriterCapacity(value any, keys []string) (WriterCapacity, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterCapacity{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterCapacity{}
	if x, ok := v.required(body, "phase", prefix); ok {
		result.Phase = v.choice(x, location(prefix, "phase"), []string{"building", "delivering"})
	}
	if x, ok := v.required(body, "expected_revision", prefix); ok {
		result.ExpectedRevision = v.strictInteger(x, location(prefix, "expected_revision"), 0)
	}
	if x, ok := body["handoff_head"]; ok && x != nil {
		text := v.text(x, location(prefix, "handoff_head"), false, 0, 0, sha)
		result.HandoffHead = &text
	}
	v.extras(keys, []string{"phase", "expected_revision", "handoff_head"}, prefix)
	return result, v.issues
}
