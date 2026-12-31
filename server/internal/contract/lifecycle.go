package contract

import "encoding/json"

type Versioned struct {
	ExpectedVersion json.Number `json:"expected_version"`
}

type Cancellation struct {
	ExpectedVersion    json.Number `json:"expected_version"`
	Reason             string      `json:"reason"`
	RepairRetirement   bool        `json:"repair_retirement,omitempty"`
	ReasonCategory     string      `json:"reason_category,omitempty"`
	SupersededBy       []string    `json:"superseded_by,omitempty"`
	DropDependentEdges bool        `json:"drop_dependent_edges,omitempty"`
	CascadeCancel      bool        `json:"cascade_cancel,omitempty"`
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
	if x, ok := body["drop_dependent_edges"]; ok {
		result.DropDependentEdges = v.boolean(x, location(prefix, "drop_dependent_edges"), true)
	}
	if x, ok := body["cascade_cancel"]; ok {
		result.CascadeCancel = v.boolean(x, location(prefix, "cascade_cancel"), true)
	}
	if result.DropDependentEdges && result.CascadeCancel ||
		(result.DropDependentEdges || result.CascadeCancel) && len(result.SupersededBy) > 0 {
		v.issue("Choose only one dependent disposition: drop edges, supersede, or cascade-cancel", prefix)
	}
	v.extras(keys, []string{"expected_version", "reason", "repair_retirement", "reason_category", "superseded_by",
		"drop_dependent_edges", "cascade_cancel"}, prefix)
	return result, v.issues
}

// ExternalDelivery is GitHub evidence, verified by the caller, that work for a checked_in
// item was merged outside a Phalanx writer.
type ExternalDelivery struct {
	ExpectedVersion json.Number   `json:"expected_version"`
	Reason          string        `json:"reason"`
	CaptainID       *string       `json:"captain_id"`
	Repair          bool          `json:"repair"`
	TargetBase      string        `json:"target_base"`
	PR              *ObservedPull `json:"pr"`
}

func ValidateExternalDelivery(value any, keys []string) (ExternalDelivery, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return ExternalDelivery{}, modelIssue(prefix)
	}
	v, result := validator{}, ExternalDelivery{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, ok := v.required(body, "reason", prefix); ok {
		result.Reason = v.text(x, location(prefix, "reason"), true, 1, 16000, nil)
	}
	if x, ok := body["captain_id"]; ok && x != nil {
		text := v.text(x, location(prefix, "captain_id"), false, 0, 0, identifier)
		result.CaptainID = &text
	}
	if x, ok := body["repair"]; ok {
		result.Repair = v.boolean(x, location(prefix, "repair"), true)
	}
	if x, ok := v.required(body, "target_base", prefix); ok {
		result.TargetBase = v.text(x, location(prefix, "target_base"), false, 1, 255, nil)
	}
	if x, ok := v.required(body, "pr", prefix); ok {
		result.PR = v.observedPull(x, location(prefix, "pr"))
	}
	v.extras(keys, []string{"expected_version", "reason", "captain_id", "repair", "target_base", "pr"}, prefix)
	if len(v.issues) == 0 && (result.PR == nil || !result.PR.Merged || result.PR.State != "closed" ||
		result.PR.Draft || result.PR.MergeCommit == nil || result.PR.MergedAt == nil) {
		v.valueError(location(prefix, "pr"), "External delivery describes a merged, closed, non-draft PR with its merge commit and time")
	}
	return result, v.issues
}
