package contract

import (
	"encoding/json"
	"math/big"
)

type DispatchUpdate struct {
	Paused             *bool          `json:"paused,omitempty"`
	MaxWriters         *json.Number   `json:"max_writers,omitempty"`
	MaxBuildingWriters *json.Number   `json:"max_building_writers,omitempty"`
	PauseScope         *DispatchScope `json:"pause_scope,omitempty"`
	ResumeScope        *DispatchScope `json:"resume_scope,omitempty"`
	// QuotaPausePercent sets the remaining-quota threshold for proactive scoped pauses; 0 disables them.
	QuotaPausePercent *json.Number `json:"quota_pause_percent,omitempty"`
}

// DispatchScope names one Captain runtime and, optionally, one account of it.
type DispatchScope struct {
	Runtime string `json:"runtime"`
	Account string `json:"account"`
	Reason  string `json:"reason,omitempty"`
}

func (v *validator) dispatchScope(value any, prefix []any, pausing bool) *DispatchScope {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(prefix)...)
		return nil
	}
	result := DispatchScope{}
	if value, exists := v.required(body, "runtime", prefix); exists {
		result.Runtime = v.text(value, location(prefix, "runtime"), true, 1, 200, nil)
	}
	if value, exists := body["account"]; exists && value != nil {
		result.Account = v.text(value, location(prefix, "account"), true, 1, 200, nil)
	}
	allowed := []string{"runtime", "account"}
	if pausing {
		allowed = append(allowed, "reason")
		if value, exists := v.required(body, "reason", prefix); exists {
			result.Reason = v.text(value, location(prefix, "reason"), true, 1, 2000, nil)
		}
	}
	v.extras(ObjectKeys(value), allowed, prefix)
	return &result
}

func (v *validator) dispatchLimit(value any, loc []any) *json.Number {
	number, ok := v.integerType(value, loc)
	if !ok {
		return nil
	}
	integer, _ := new(big.Int).SetString(string(number), 10)
	if integer.Sign() <= 0 {
		v.issue("Input should be greater than 0", loc)
	} else if integer.Cmp(big.NewInt(2147483647)) > 0 {
		v.issue("Input should be less than or equal to 2147483647", loc)
	}
	return &number
}

func ValidateDispatchUpdate(value any, keys []string) (DispatchUpdate, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return DispatchUpdate{}, modelIssue(prefix)
	}
	v, result := validator{}, DispatchUpdate{}
	for _, value := range body {
		if value == nil {
			v.issue("Value error, Dispatch settings cannot be null; omit unchanged fields",
				prefix)
			return result, v.issues
		}
	}
	if value, exists := body["paused"]; exists {
		paused := v.boolean(value, location(prefix, "paused"), true)
		result.Paused = &paused
	}
	if value, exists := body["max_writers"]; exists {
		result.MaxWriters = v.dispatchLimit(value, location(prefix, "max_writers"))
	}
	if value, exists := body["max_building_writers"]; exists {
		result.MaxBuildingWriters = v.dispatchLimit(value, location(prefix, "max_building_writers"))
	}
	if value, exists := body["pause_scope"]; exists {
		result.PauseScope = v.dispatchScope(value, location(prefix, "pause_scope"), true)
	}
	if value, exists := body["resume_scope"]; exists {
		result.ResumeScope = v.dispatchScope(value, location(prefix, "resume_scope"), false)
	}
	if value, exists := body["quota_pause_percent"]; exists {
		at := location(prefix, "quota_pause_percent")
		if number, ok := v.integerType(value, at); ok {
			if percent, err := number.Int64(); err != nil || percent < 0 || percent > 99 {
				v.issue("Input should be an integer from 0 (off) to 99", at)
			} else {
				result.QuotaPausePercent = &number
			}
		}
	}
	if result.PauseScope != nil && result.ResumeScope != nil && result.PauseScope.Runtime == result.ResumeScope.Runtime &&
		result.PauseScope.Account == result.ResumeScope.Account {
		v.issue("Value error, Cannot pause and resume the same dispatch scope in one update", prefix)
	}
	v.extras(keys, []string{"paused", "max_writers", "max_building_writers", "pause_scope", "resume_scope",
		"quota_pause_percent"}, prefix)
	return result, v.issues
}
