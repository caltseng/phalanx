package contract

import (
	"encoding/json"
	"fmt"
	"net/url"
	"strconv"
)

type InboxQuery struct {
	Limit     int
	AfterTime string
	AfterID   string
}

func ValidateLimit(values url.Values, fallback int) (int, []Issue) {
	v := validator{}
	if value, exists := lastQuery(values, "limit"); exists {
		fallback = v.queryLimit(value, []any{"query", "limit"}, 1, 100)
	}
	return fallback, v.issues
}

// ValidateCaptainList reads the list limit and whether the caller asked for summaries.
func ValidateCaptainList(raw string) (int, bool, []Issue) {
	values, err := url.ParseQuery(raw)
	if err != nil {
		return 0, false, []Issue{{Msg: "Malformed query", Loc: []any{"query"}}}
	}
	limit, issues := ValidateLimit(values, 25)
	view, exists := lastQuery(values, "view")
	if exists && view != "summary" && view != "full" {
		issues = append(issues, Issue{Msg: "Input should be 'summary' or 'full'", Loc: []any{"query", "view"}})
	}
	return limit, view == "summary", issues
}

func ValidateCaptainCurrentQuery(raw string) (string, []Issue) {
	v := validator{}
	values, err := url.ParseQuery(raw)
	if err != nil {
		v.issue("Malformed routing query", []any{"query"})
		return "", v.issues
	}
	if raw == "" {
		return "", nil
	}
	refs := values["session_ref"]
	loc := []any{"query", "session_ref"}
	if len(values) != 1 || len(refs) != 1 {
		v.issue("Specify exactly one session_ref for a scoped lookup", loc)
		return "", v.issues
	}
	return v.text(refs[0], loc, false, 1, 200, nil), v.issues
}

func lastQuery(values url.Values, name string) (string, bool) {
	entries, present := values[name]
	if !present || len(entries) == 0 {
		return "", false
	}
	return entries[len(entries)-1], true
}

func (v *validator) queryIntegerValue(value string, loc []any) (json.Number, bool) {
	integer, err := strconv.ParseInt(value, 10, 64)
	if err != nil {
		v.issue("Input must be a decimal integer", loc)
		return "0", false
	}
	return json.Number(strconv.FormatInt(integer, 10)), true
}

func (v *validator) queryLimit(value string, loc []any, minimum, maximum int64) int {
	number, ok := v.queryIntegerValue(value, loc)
	if !ok {
		return 0
	}
	integer, _ := number.Int64()
	if integer < minimum {
		v.issue(fmt.Sprintf("Input should be greater than or equal to %d", minimum), loc)
		return 0
	}
	if integer > maximum {
		v.issue(fmt.Sprintf("Input should be less than or equal to %d", maximum), loc)
		return 0
	}
	return int(integer)
}

func ValidateInboxQuery(values url.Values) (InboxQuery, []Issue) {
	v := validator{}
	result := InboxQuery{Limit: 50}
	if value, present := lastQuery(values, "limit"); present {
		result.Limit = v.queryLimit(value, []any{"query", "limit"}, 1, 100)
	}
	if value, present := lastQuery(values, "after_time"); present {
		result.AfterTime = v.text(value, []any{"query", "after_time"}, false, 0, 40, nil)
	}
	if value, present := lastQuery(values, "after_id"); present {
		result.AfterID = v.text(value, []any{"query", "after_id"}, false, 0, 0, identifier)
	}
	return result, v.issues
}
