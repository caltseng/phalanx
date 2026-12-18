package contract

type IssueClosure struct {
	ClaimID        string
	ReserveComment *bool
	Outcome        string
	Reason         string
}

func ValidateIssueClosure(value any, keys []string) (IssueClosure, []Issue) {
	at := []any{"body"}
	body, ok := object(value)
	if !ok {
		return IssueClosure{}, modelIssue(at)
	}
	v := validator{}
	result := IssueClosure{}
	if id, ok := v.required(body, "claim_id", at); ok {
		result.ClaimID = v.text(id, location(at, "claim_id"), false, 16, 100, identifier)
	}
	if outcome, ok := body["outcome"]; ok {
		result.Outcome = v.choice(outcome, location(at, "outcome"), []string{"closed", "already_closed", "skipped"})
	}
	if reason, ok := body["reason"]; ok {
		result.Reason = v.text(reason, location(at, "reason"), true, 1, 400, singleLine)
	}
	if reserve, ok := body["reserve_comment"]; ok {
		value := v.boolean(reserve, location(at, "reserve_comment"), false)
		result.ReserveComment = &value
	}
	if len(v.issues) == 0 && (result.Outcome == "") != (result.Reason == "") {
		v.issue("Outcome and reason must be supplied together", at)
	}
	if result.ReserveComment != nil && result.Outcome != "" {
		v.issue("Comment reservation and closure outcome must be supplied separately", at)
	}
	v.extras(keys, []string{"claim_id", "reserve_comment", "outcome", "reason"}, at)
	return result, v.issues
}
