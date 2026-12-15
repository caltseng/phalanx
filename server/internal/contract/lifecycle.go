package contract

import "encoding/json"

type Versioned struct {
	ExpectedVersion json.Number `json:"expected_version"`
}

type Cancellation struct {
	ExpectedVersion  json.Number `json:"expected_version"`
	Reason           string      `json:"reason"`
	RepairRetirement bool        `json:"repair_retirement,omitempty"`
	ReasonCategory   string      `json:"reason_category,omitempty"`
	SupersededBy     []string    `json:"superseded_by,omitempty"`
}

func ValidateVersioned(value any, keys []string) (Versioned, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return Versioned{}, modelIssue(prefix)
	}
	v := validator{}
	result := Versioned{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	v.extras(keys, []string{"expected_version"}, prefix)
	return result, v.issues
}

func ValidateCancellation(value any, keys []string) (Cancellation, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return Cancellation{}, modelIssue(prefix)
	}
	v := validator{}
	result := Cancellation{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, ok := v.required(body, "reason", prefix); ok {
		result.Reason = v.text(x, location(prefix, "reason"), true, 1, 16000, nil)
	}
	if x, ok := body["repair_retirement"]; ok {
		result.RepairRetirement = v.boolean(x, location(prefix, "repair_retirement"), true)
	}
	if x, ok := body["reason_category"]; ok {
		result.ReasonCategory = v.choice(x, location(prefix, "reason_category"),
			[]string{"superseded", "duplicate", "withdrawn", "obsolete"})
	}
	if x, ok := body["superseded_by"]; ok {
		at := location(prefix, "superseded_by")
		result.SupersededBy = v.texts(x, at, 32)
		seen := map[string]bool{}
		for i, id := range result.SupersededBy {
			if seen[id] {
				v.issue("Replacement item IDs must be unique", location(at, i))
			}
			seen[id] = true
		}
		if len(result.SupersededBy) == 0 {
			v.issue("At least one replacement item ID is required", at)
		} else if result.ReasonCategory != "" && result.ReasonCategory != "superseded" &&
			result.ReasonCategory != "duplicate" {
			v.issue("Replacement items require a superseded or duplicate reason category", at)
		}
	} else if result.ReasonCategory == "superseded" {
		v.issue("Replacement item IDs are required for supersession", location(prefix, "superseded_by"))
	}
	v.extras(keys, []string{"expected_version", "reason", "repair_retirement", "reason_category", "superseded_by"}, prefix)
	return result, v.issues
}
