package contract

import (
	"encoding/json"
	"math/big"
	"strconv"
)

const ScoutLoginPattern = `^[A-Za-z0-9][A-Za-z0-9-]{0,38}$`
const ScoutAuthorPattern = `^[A-Za-z0-9][A-Za-z0-9-]{0,92}(?:\[bot\])?$`

type ScoutSettings struct {
	ExpectedRevision json.Number `json:"expected_revision"`
	Enabled          bool        `json:"enabled"`
	CadenceMinutes   int64       `json:"cadence_minutes"`
	AuthorLogin      string      `json:"author_login"`
	AuthorID         json.Number `json:"author_id"`
	// Repositories is an explicit owner override; nil selects every eligible registered repository.
	Repositories []string `json:"repositories"`
	// Actor is the authenticated principal set by the HTTP layer, never the request body.
	Actor string `json:"-"`
}

type ScoutClaim struct {
	CaptainID string `json:"captain_id"`
}

type ScoutIssue struct {
	Number      json.Number  `json:"number"`
	AuthorLogin *string      `json:"author_login"`
	AuthorID    *json.Number `json:"author_id"`
	State       string       `json:"state"`
	Title       string       `json:"title"`
	Body        string       `json:"body"`
	UpdatedAt   Timestamp    `json:"updated_at"`
}

type ScoutPage struct {
	ClaimID       string       `json:"claim_id"`
	RepositoryID  string       `json:"repository_id"`
	Page          json.Number  `json:"page"`
	VerifiedLogin string       `json:"verified_login"`
	VerifiedID    json.Number  `json:"verified_id"`
	Issues        []ScoutIssue `json:"issues"`
	HasMore       bool         `json:"has_more"`
	// LastUpdatedAt is the update time of the last listed row, pull requests included; nil for an empty page.
	LastUpdatedAt *Timestamp `json:"last_updated_at"`
	// Unavailable lists approved issues GitHub no longer serves from this repository.
	Unavailable []json.Number `json:"unavailable"`
	// Transport preference, not part of the durable page receipt.
	ClaimNext bool `json:"-"`
}

type ScoutCandidates struct {
	ClaimID      string        `json:"claim_id"`
	RepositoryID string        `json:"repository_id"`
	Numbers      []json.Number `json:"numbers"`
}

// A page lists up to 100 GitHub issues and re-fetches up to ScoutApprovedLimit approved ones.
const ScoutApprovedLimit = 100
const scoutPageIssues = 100 + ScoutApprovedLimit

type ScoutFailure struct {
	ClaimID           string       `json:"claim_id"`
	Kind              string       `json:"kind"`
	HTTPStatus        *json.Number `json:"http_status"`
	RetryAfterSeconds json.Number  `json:"retry_after_seconds"`
}

type ScoutDecision struct {
	ExpectedFingerprint string `json:"expected_fingerprint"`
	Decision            string `json:"decision"`
}

func (v *validator) positive(value any, at []any) json.Number {
	number, ok := v.integerType(value, at)
	if ok {
		integer, _ := new(big.Int).SetString(string(number), 10)
		if integer.Sign() <= 0 {
			v.issue("Input should be greater than 0", at)
		}
	}
	return number
}

func (v *validator) scoutCadence(value any, at []any) int64 {
	number, ok := value.(json.Number)
	if ok {
		integer, err := strconv.ParseFloat(string(number), 64)
		if err == nil {
			for _, choice := range []int64{15, 30, 60, 180, 360, 720, 1440} {
				if integer == float64(choice) {
					return choice
				}
			}
		}
	}
	expected := "15, 30, 60, 180, 360, 720 or 1440"
	v.issue("Input should be "+expected, at)
	return 60
}

func ValidateScoutSettings(value any, keys []string) (ScoutSettings, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutSettings{}, modelIssue(at)
	}
	v, result := validator{}, ScoutSettings{CadenceMinutes: 60}
	if value, exists := v.required(body, "expected_revision", at); exists {
		result.ExpectedRevision = v.strictInteger(value, location(at, "expected_revision"), 0)
	}
	if value, exists := body["enabled"]; exists {
		result.Enabled = v.boolean(value, location(at, "enabled"), true)
	}
	if value, exists := body["cadence_minutes"]; exists {
		result.CadenceMinutes = v.scoutCadence(value, location(at, "cadence_minutes"))
	}
	if value, exists := v.required(body, "author_login", at); exists {
		result.AuthorLogin = v.text(value, location(at, "author_login"), false, 0, 0, scoutLogin)
	}
	if value, exists := v.required(body, "author_id", at); exists {
		result.AuthorID = v.positive(value, location(at, "author_id"))
	}
	if value, exists := body["repositories"]; exists && value != nil {
		where := location(at, "repositories")
		result.Repositories = []string{}
		if v.list(value, where, 100, func(entry any, at []any) {
			result.Repositories = append(result.Repositories, v.text(entry, at, false, 0, 0, identifier))
		}) && len(result.Repositories) == 0 {
			v.issue("List should have at least 1 item after validation, not 0", where)
		}
	}
	v.extras(keys, []string{"expected_revision", "enabled", "cadence_minutes", "author_login", "author_id", "repositories"}, at)
	if len(v.issues) == 0 {
		seen := map[string]bool{}
		for _, repository := range result.Repositories {
			if seen[repository] {
				v.valueError(at, "Scout repositories must be unique")
				break
			}
			seen[repository] = true
		}
	}
	return result, v.issues
}

func ValidateScoutClaim(value any, keys []string) (ScoutClaim, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutClaim{}, modelIssue(at)
	}
	v, result := validator{}, ScoutClaim{}
	if value, exists := v.required(body, "captain_id", at); exists {
		result.CaptainID = v.text(value, location(at, "captain_id"), false, 0, 0, identifier)
	}
	v.extras(keys, []string{"captain_id"}, at)
	return result, v.issues
}

func (v *validator) scoutIssue(value any, at []any) ScoutIssue {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return ScoutIssue{}
	}
	result := ScoutIssue{}
	if value, exists := v.required(body, "number", at); exists {
		result.Number = v.positive(value, location(at, "number"))
	}
	if value, exists := v.required(body, "author_login", at); exists && value != nil {
		text := v.text(value, location(at, "author_login"), false, 0, 0, scoutAuthor)
		result.AuthorLogin = &text
	}
	if value, exists := v.required(body, "author_id", at); exists && value != nil {
		number := v.positive(value, location(at, "author_id"))
		result.AuthorID = &number
	}
	if value, exists := v.required(body, "state", at); exists {
		result.State = v.choice(value, location(at, "state"), []string{"open", "closed"})
	}
	if value, exists := v.required(body, "title", at); exists {
		result.Title = v.text(value, location(at, "title"), false, 1, 16000, nil)
	}
	if value, exists := v.required(body, "body", at); exists {
		result.Body = v.text(value, location(at, "body"), false, 0, 1000000, nil)
	}
	if value, exists := v.required(body, "updated_at", at); exists {
		result.UpdatedAt = v.timestamp(value, location(at, "updated_at"))
	}
	v.extras(ObjectKeys(value), []string{"number", "author_login", "author_id", "state", "title", "body", "updated_at"}, at)
	return result
}

func ValidateScoutPage(value any, keys []string) (ScoutPage, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutPage{}, modelIssue(at)
	}
	v, result := validator{}, ScoutPage{Issues: []ScoutIssue{}, Unavailable: []json.Number{}}
	if value, exists := v.required(body, "claim_id", at); exists {
		result.ClaimID = v.text(value, location(at, "claim_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "repository_id", at); exists {
		result.RepositoryID = v.text(value, location(at, "repository_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "page", at); exists {
		result.Page = v.positive(value, location(at, "page"))
	}
	if value, exists := v.required(body, "verified_login", at); exists {
		result.VerifiedLogin = v.text(value, location(at, "verified_login"), false, 0, 0, scoutLogin)
	}
	if value, exists := v.required(body, "verified_id", at); exists {
		result.VerifiedID = v.positive(value, location(at, "verified_id"))
	}
	if value, exists := v.required(body, "issues", at); exists {
		v.list(value, location(at, "issues"), scoutPageIssues, func(entry any, at []any) {
			result.Issues = append(result.Issues, v.scoutIssue(entry, at))
		})
	}
	if value, exists := v.required(body, "has_more", at); exists {
		result.HasMore = v.boolean(value, location(at, "has_more"), false)
	}
	if value, exists := v.required(body, "last_updated_at", at); exists && value != nil {
		updated := v.timestamp(value, location(at, "last_updated_at"))
		result.LastUpdatedAt = &updated
	}
	if value, exists := body["unavailable"]; exists {
		result.Unavailable = v.issueNumbers(value, location(at, "unavailable"), ScoutApprovedLimit)
	}
	v.extras(keys, []string{"claim_id", "repository_id", "page", "verified_login", "verified_id", "issues", "has_more",
		"last_updated_at", "unavailable"}, at)
	return result, v.issues
}

func (v *validator) issueNumbers(value any, at []any, limit int) []json.Number {
	result := []json.Number{}
	v.list(value, at, limit, func(entry any, at []any) {
		result = append(result, v.positive(entry, at))
	})
	return result
}

func ValidateScoutCandidates(value any, keys []string) (ScoutCandidates, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutCandidates{}, modelIssue(at)
	}
	v, result := validator{}, ScoutCandidates{}
	if value, exists := v.required(body, "claim_id", at); exists {
		result.ClaimID = v.text(value, location(at, "claim_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "repository_id", at); exists {
		result.RepositoryID = v.text(value, location(at, "repository_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "numbers", at); exists {
		result.Numbers = v.issueNumbers(value, location(at, "numbers"), scoutPageIssues)
	}
	v.extras(keys, []string{"claim_id", "repository_id", "numbers"}, at)
	return result, v.issues
}

func ValidateScoutFailure(value any, keys []string) (ScoutFailure, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutFailure{}, modelIssue(at)
	}
	v, result := validator{}, ScoutFailure{RetryAfterSeconds: "300"}
	if value, exists := v.required(body, "claim_id", at); exists {
		result.ClaimID = v.text(value, location(at, "claim_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "kind", at); exists {
		result.Kind = v.choice(value, location(at, "kind"), []string{"github", "identity", "credential", "api"})
	}
	if value, exists := body["http_status"]; exists && value != nil {
		number := v.strictInteger(value, location(at, "http_status"), 100)
		result.HTTPStatus = &number
		integer, _ := new(big.Int).SetString(string(number), 10)
		if integer.Cmp(big.NewInt(599)) > 0 {
			v.issue("Input should be less than or equal to 599", location(at, "http_status"))
		}
	}
	if value, exists := body["retry_after_seconds"]; exists {
		result.RetryAfterSeconds = v.strictInteger(value, location(at, "retry_after_seconds"), 0)
		integer, _ := new(big.Int).SetString(string(result.RetryAfterSeconds), 10)
		if integer.Cmp(big.NewInt(604800)) > 0 {
			v.issue("Input should be less than or equal to 604800", location(at, "retry_after_seconds"))
		}
	}
	v.extras(keys, []string{"claim_id", "kind", "http_status", "retry_after_seconds"}, at)
	return result, v.issues
}

func ValidateScoutDecision(value any, keys []string) (ScoutDecision, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ScoutDecision{}, modelIssue(at)
	}
	v, result := validator{}, ScoutDecision{}
	if value, exists := v.required(body, "expected_fingerprint", at); exists {
		result.ExpectedFingerprint = v.text(value, location(at, "expected_fingerprint"), false, 0, 0, revision)
	}
	if value, exists := v.required(body, "decision", at); exists {
		result.Decision = v.choice(value, location(at, "decision"), []string{"approved", "declined"})
	}
	v.extras(keys, []string{"expected_fingerprint", "decision"}, at)
	return result, v.issues
}

func ValidatePathInteger(value, name string) (json.Number, []Issue) {
	v := validator{}
	number, _ := v.queryIntegerValue(value, []any{"path", name})
	return number, v.issues
}
