package contract

import (
	"encoding/json"
	"errors"
	"time"
)

const MaxUsageCounter = MaxSafeInteger
const UsageAmountPattern = `^(0|[1-9][0-9]{0,14})(\.[0-9]{1,9})?$`

// UsageClockSkew tolerates submitting hosts whose clocks run slightly ahead of the server's.
const UsageClockSkew = 60 * time.Second

var TokenFields = []string{"input", "output", "cache_read", "cache_write", "reasoning", "total"}

// SumUsageCounters retains exact subtotals, using text above the JSON-safe bound.
func SumUsageCounters(counters []json.Number) (any, error) {
	sum, err := SumNumbers(counters)
	if sum == nil || err != nil {
		return sum, err
	}
	total, ok := sum.(json.Number)
	if !ok {
		return nil, errors.New("Included usage counter is not an integer")
	}
	if value, err := total.Int64(); value > MaxUsageCounter || err != nil && total[0] != '-' {
		return string(total), nil
	}
	return total, nil
}

type Tokens struct {
	Input      *json.Number `json:"input"`
	Output     *json.Number `json:"output"`
	CacheRead  *json.Number `json:"cache_read"`
	CacheWrite *json.Number `json:"cache_write"`
	Reasoning  *json.Number `json:"reasoning"`
	Total      *json.Number `json:"total"`
}

func (tokens Tokens) Fields() map[string]*json.Number {
	return map[string]*json.Number{"input": tokens.Input, "output": tokens.Output, "cache_read": tokens.CacheRead,
		"cache_write": tokens.CacheWrite, "reasoning": tokens.Reasoning, "total": tokens.Total}
}

type Quantity struct {
	Amount string `json:"amount"`
	Unit   string `json:"unit"`
	Basis  string `json:"basis"`
	Source string `json:"source"`
}

type CounterCoverage struct {
	Events   int64        `json:"events"`
	Measured int64        `json:"measured"`
	Subtotal *json.Number `json:"subtotal,omitempty"`
}

// ModelUsage is one agent's usage of one model at one price class. Its counters are already in the snapshot's tokens.
type ModelUsage struct {
	Agent        string       `json:"agent"`
	Model        *string      `json:"model"`
	Pricing      string       `json:"pricing"`
	Messages     json.Number  `json:"messages"`
	Tokens       Tokens       `json:"tokens"`
	CacheWrite1h *json.Number `json:"cache_write_1h,omitempty"`
}

type SubagentCoverage struct {
	Included json.Number `json:"included"`
	Missing  json.Number `json:"missing"`
}

type UsageSnapshot struct {
	Runtime       string                     `json:"runtime"`
	Provider      string                     `json:"provider"`
	Account       string                     `json:"account"`
	Origin        string                     `json:"origin"`
	SessionID     string                     `json:"session_id"`
	Source        string                     `json:"source"`
	SourceVersion string                     `json:"source_version"`
	Epoch         string                     `json:"epoch"`
	Model         *string                    `json:"model"`
	Sequence      json.Number                `json:"sequence"`
	WindowStart   Timestamp                  `json:"window_start"`
	Cutoff        Timestamp                  `json:"cutoff"`
	ObservedAt    Timestamp                  `json:"observed_at"`
	Scope         string                     `json:"scope"`
	Status        string                     `json:"status"`
	Reason        string                     `json:"reason"`
	Tokens        Tokens                     `json:"tokens"`
	TokenCoverage map[string]CounterCoverage `json:"token_coverage,omitempty"`
	ModelUsage    []ModelUsage               `json:"model_usage,omitempty"`
	Subagents     *SubagentCoverage          `json:"subagents,omitempty"`
	Credits       *Quantity                  `json:"credits"`
	Money         *Quantity                  `json:"money"`
}

type CaptainUsage struct {
	CaptainID            string        `json:"captain_id"`
	Snapshot             UsageSnapshot `json:"snapshot"`
	ReconcileUnavailable bool          `json:"reconcile_unavailable,omitempty"`
}

func (v *validator) tokenCoverage(value any, at []any, tokens Tokens) map[string]CounterCoverage {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return nil
	}
	v.extras(ObjectKeys(value), TokenFields, at)
	result := make(map[string]CounterCoverage, len(body))
	var windowEvents int64
	fields := tokens.Fields()
	for _, name := range TokenFields {
		value, exists := body[name]
		if !exists {
			continue
		}
		path := location(at, name)
		entry, ok := object(value)
		if !ok {
			v.issues = append(v.issues, modelIssue(path)...)
			continue
		}
		start := len(v.issues)
		coverage := CounterCoverage{}
		if count, exists := v.required(entry, "events", path); exists {
			coverage.Events, _ = v.usageCounter(count, location(path, "events")).Int64()
		}
		if count, exists := v.required(entry, "measured", path); exists {
			coverage.Measured, _ = v.usageCounter(count, location(path, "measured")).Int64()
		}
		if subtotal, exists := entry["subtotal"]; exists {
			count := v.usageCounter(subtotal, location(path, "subtotal"))
			coverage.Subtotal = &count
		}
		v.extras(ObjectKeys(value), []string{"events", "measured", "subtotal"}, path)
		if len(v.issues) == start {
			switch {
			case coverage.Events == 0 || coverage.Measured > coverage.Events ||
				windowEvents != 0 && coverage.Events != windowEvents:
				v.valueError(path, "Counter coverage must agree with the positive event count for the window")
			case (fields[name] != nil) != (coverage.Measured == coverage.Events) ||
				(coverage.Subtotal != nil) != (coverage.Measured > 0 && coverage.Measured < coverage.Events):
				v.valueError(path, "Use a total for full coverage, a subtotal for partial coverage, and neither for zero coverage")
			}
			windowEvents = coverage.Events
		}
		result[name] = coverage
	}
	return result
}

func (v *validator) modelUsage(value any, at []any) ModelUsage {
	result := ModelUsage{}
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return result
	}
	start := len(v.issues)
	if value, exists := v.required(body, "agent", at); exists {
		result.Agent = v.choice(value, location(at, "agent"), []string{"main", "subagent"})
	}
	if value, exists := body["model"]; exists && value != nil {
		text := v.text(value, location(at, "model"), true, 1, 200, nil)
		result.Model = &text
	}
	if value, exists := v.required(body, "pricing", at); exists {
		result.Pricing = v.choice(value, location(at, "pricing"), []string{"standard", "over_100k", "other"})
	}
	if value, exists := v.required(body, "messages", at); exists {
		result.Messages = v.safeInteger(value, location(at, "messages"), 1)
	}
	if value, exists := v.required(body, "tokens", at); exists {
		result.Tokens = v.tokens(value, location(at, "tokens"))
	}
	if value, exists := body["cache_write_1h"]; exists && value != nil {
		count := v.usageCounter(value, location(at, "cache_write_1h"))
		result.CacheWrite1h = &count
	}
	v.extras(ObjectKeys(value), []string{"agent", "model", "pricing", "messages", "tokens", "cache_write_1h"}, at)
	if len(v.issues) == start && result.CacheWrite1h != nil {
		hour, _ := result.CacheWrite1h.Int64()
		written := int64(-1)
		if result.Tokens.CacheWrite != nil {
			written, _ = result.Tokens.CacheWrite.Int64()
		}
		if hour > written {
			v.valueError(at, "One-hour cache writes must be part of the recorded cache writes")
		}
	}
	return result
}

func (v *validator) subagentCoverage(value any, at []any) *SubagentCoverage {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return nil
	}
	result := &SubagentCoverage{}
	if value, exists := v.required(body, "included", at); exists {
		result.Included = v.usageCounter(value, location(at, "included"))
	}
	if value, exists := v.required(body, "missing", at); exists {
		result.Missing = v.usageCounter(value, location(at, "missing"))
	}
	v.extras(ObjectKeys(value), []string{"included", "missing"}, at)
	return result
}

func (v *validator) usageCounter(value any, at []any) json.Number {
	return v.safeInteger(value, at, 0)
}

func (v *validator) tokens(value any, at []any) Tokens {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return Tokens{}
	}
	result := Tokens{}
	fields := []**json.Number{&result.Input, &result.Output, &result.CacheRead, &result.CacheWrite, &result.Reasoning, &result.Total}
	for index, name := range TokenFields {
		if value, exists := body[name]; exists && value != nil {
			number := v.usageCounter(value, location(at, name))
			*fields[index] = &number
		}
	}
	v.extras(ObjectKeys(value), TokenFields, at)
	return result
}

func (v *validator) quantity(value any, at []any) *Quantity {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return nil
	}
	result := &Quantity{}
	if value, exists := v.required(body, "amount", at); exists {
		result.Amount = v.text(value, location(at, "amount"), false, 0, 0, usageAmount)
	}
	if value, exists := v.required(body, "unit", at); exists {
		result.Unit = v.text(value, location(at, "unit"), true, 1, 200, nil)
	}
	if value, exists := v.required(body, "basis", at); exists {
		result.Basis = v.choice(value, location(at, "basis"), []string{"provider_reported", "estimated"})
	}
	if value, exists := v.required(body, "source", at); exists {
		result.Source = v.text(value, location(at, "source"), true, 1, 200, nil)
	}
	v.extras(ObjectKeys(value), []string{"amount", "unit", "basis", "source"}, at)
	return result
}

func (v *validator) usageSnapshot(value any, at []any, keys []string, now time.Time) UsageSnapshot {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return UsageSnapshot{}
	}
	start := len(v.issues)
	result := UsageSnapshot{}
	names := []string{"runtime", "provider", "account", "origin", "session_id", "source", "source_version", "epoch"}
	fields := []*string{&result.Runtime, &result.Provider, &result.Account, &result.Origin, &result.SessionID,
		&result.Source, &result.SourceVersion, &result.Epoch}
	for index, name := range names {
		if value, exists := v.required(body, name, at); exists {
			*fields[index] = v.text(value, location(at, name), true, 1, 200, nil)
		}
	}
	if value, exists := body["model"]; exists && value != nil {
		text := v.text(value, location(at, "model"), true, 1, 200, nil)
		result.Model = &text
	}
	if value, exists := v.required(body, "sequence", at); exists {
		result.Sequence = v.usageCounter(value, location(at, "sequence"))
	}
	dates := []*Timestamp{&result.WindowStart, &result.Cutoff, &result.ObservedAt}
	for index, name := range []string{"window_start", "cutoff", "observed_at"} {
		if value, exists := v.required(body, name, at); exists {
			*dates[index] = v.timestamp(value, location(at, name))
		}
	}
	if value, exists := v.required(body, "scope", at); exists {
		result.Scope = v.choice(value, location(at, "scope"), []string{"item_exclusive", "session_lifetime"})
	}
	if value, exists := v.required(body, "status", at); exists {
		result.Status = v.choice(value, location(at, "status"), []string{"observed", "partial", "unavailable", "pending_final"})
	}
	if value, exists := v.required(body, "reason", at); exists {
		result.Reason = v.text(value, location(at, "reason"), true, 1, 1000, nil)
	}
	if value, exists := body["tokens"]; exists {
		result.Tokens = v.tokens(value, location(at, "tokens"))
	}
	if value, exists := body["token_coverage"]; exists {
		result.TokenCoverage = v.tokenCoverage(value, location(at, "token_coverage"), result.Tokens)
	}
	if value, exists := body["model_usage"]; exists {
		v.list(value, location(at, "model_usage"), 100, func(entry any, path []any) {
			result.ModelUsage = append(result.ModelUsage, v.modelUsage(entry, path))
		})
	}
	if value, exists := body["subagents"]; exists && value != nil {
		result.Subagents = v.subagentCoverage(value, location(at, "subagents"))
	}
	if value, exists := body["credits"]; exists && value != nil {
		result.Credits = v.quantity(value, location(at, "credits"))
	}
	if value, exists := body["money"]; exists && value != nil {
		result.Money = v.quantity(value, location(at, "money"))
	}
	v.extras(keys, []string{"runtime", "provider", "account", "origin", "session_id", "source", "source_version",
		"epoch", "model", "sequence", "window_start", "cutoff", "observed_at", "scope", "status", "reason",
		"tokens", "token_coverage", "model_usage", "subagents", "credits", "money"}, at)
	if len(v.issues) == start {
		known := result.Credits != nil || result.Money != nil
		for _, number := range result.Tokens.Fields() {
			known = known || number != nil
		}
		message := ""
		switch {
		case result.WindowStart.After(result.Cutoff.Time) || result.Cutoff.After(result.ObservedAt.Time):
			message = "Usage window must precede observation"
		case result.ObservedAt.After(now.Add(UsageClockSkew)):
			message = "Usage observation cannot be in the future"
		case result.Status == "unavailable" && (known || len(result.TokenCoverage) != 0 || len(result.ModelUsage) != 0):
			message = "Unavailable acquisition must not invent or erase numeric counters"
		case result.Status != "unavailable" && !known:
			message = "Numeric usage status requires a supplied measurement; otherwise use unavailable"
		}
		if message != "" {
			v.valueError(at, message)
		}
	}
	return result
}

func ValidateUsageSnapshot(value any, keys []string, now time.Time) (UsageSnapshot, []Issue) {
	v := validator{}
	result := v.usageSnapshot(value, []any{"body"}, keys, now)
	return result, v.issues
}

func ValidateCaptainUsage(value any, keys []string, now time.Time) (CaptainUsage, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return CaptainUsage{}, modelIssue(at)
	}
	v, result := validator{}, CaptainUsage{}
	if value, exists := v.required(body, "captain_id", at); exists {
		result.CaptainID = v.text(value, location(at, "captain_id"), false, 0, 0, identifier)
	}
	if value, exists := v.required(body, "snapshot", at); exists {
		result.Snapshot = v.usageSnapshot(value, location(at, "snapshot"), ObjectKeys(value), now)
	}
	if value, exists := body["reconcile_unavailable"]; exists {
		result.ReconcileUnavailable = v.boolean(value, location(at, "reconcile_unavailable"), true)
	}
	v.extras(keys, []string{"captain_id", "snapshot", "reconcile_unavailable"}, at)
	return result, v.issues
}
