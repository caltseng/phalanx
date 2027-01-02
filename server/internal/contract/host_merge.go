package contract

// MergeAuthorization names what the owner allows the host to merge: one item's PR,
// or every sandboxed PR of a repository or writer runtime.
type MergeAuthorization struct {
	ItemID       *string `json:"item_id,omitempty"`
	RepositoryID *string `json:"repository_id,omitempty"`
	Runtime      *string `json:"runtime,omitempty"`
}

type MergeWithdrawal struct {
	ID string `json:"id"`
}

// HostMerge is the host's claim on, or outcome of, one merge request.
type HostMerge struct {
	CaptainID   string  `json:"captain_id"`
	RequestID   string  `json:"request_id"`
	Outcome     string  `json:"outcome"`
	MergeCommit *string `json:"merge_commit,omitempty"`
	Reason      *string `json:"reason,omitempty"`
}

func ValidateMergeAuthorization(value any, keys []string) (MergeAuthorization, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return MergeAuthorization{}, modelIssue(at)
	}
	v, result := validator{}, MergeAuthorization{}
	named := 0
	if x, ok := body["item_id"]; ok {
		text := v.text(x, location(at, "item_id"), false, 0, 0, identifier)
		result.ItemID, named = &text, named+1
	}
	if x, ok := body["repository_id"]; ok {
		text := v.text(x, location(at, "repository_id"), false, 0, 0, identifier)
		result.RepositoryID, named = &text, named+1
	}
	if x, ok := body["runtime"]; ok {
		text := v.text(x, location(at, "runtime"), true, 1, 200, nil)
		result.Runtime, named = &text, named+1
	}
	v.extras(keys, []string{"item_id", "repository_id", "runtime"}, at)
	if len(v.issues) == 0 && named != 1 {
		v.issue("Value error, Name exactly one of item_id, repository_id or runtime", at)
	}
	return result, v.issues
}

func ValidateMergeWithdrawal(value any, keys []string) (MergeWithdrawal, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return MergeWithdrawal{}, modelIssue(at)
	}
	v, result := validator{}, MergeWithdrawal{}
	if x, ok := v.required(body, "id", at); ok {
		result.ID = v.text(x, location(at, "id"), false, 0, 0, identifier)
	}
	v.extras(keys, []string{"id"}, at)
	return result, v.issues
}

func ValidateMergeRequest(value any, keys []string) (ReviewHead, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return ReviewHead{}, modelIssue(at)
	}
	v := validator{}
	result := v.reviewHead(body, at)
	v.extras(keys, []string{"expected_version", "pr_url", "head"}, at)
	return result, v.issues
}

func ValidateHostMerge(value any, keys []string) (HostMerge, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return HostMerge{}, modelIssue(at)
	}
	v, result := validator{}, HostMerge{}
	if x, ok := v.required(body, "captain_id", at); ok {
		result.CaptainID = v.text(x, location(at, "captain_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "request_id", at); ok {
		result.RequestID = v.text(x, location(at, "request_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "outcome", at); ok {
		result.Outcome = v.choice(x, location(at, "outcome"), []string{"started", "merged", "refused"})
	}
	if x, ok := body["merge_commit"]; ok {
		text := v.text(x, location(at, "merge_commit"), false, 0, 0, sha)
		result.MergeCommit = &text
	}
	if x, ok := body["reason"]; ok {
		text := v.text(x, location(at, "reason"), true, 1, 2000, nil)
		result.Reason = &text
	}
	v.extras(keys, []string{"captain_id", "request_id", "outcome", "merge_commit", "reason"}, at)
	if len(v.issues) == 0 && ((result.Outcome == "merged") != (result.MergeCommit != nil) ||
		(result.Outcome == "refused") != (result.Reason != nil)) {
		v.issue("Value error, Only merged takes merge_commit, and only refused takes reason; each is required", at)
	}
	return result, v.issues
}
