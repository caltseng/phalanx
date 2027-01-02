package storage

// MergeAuthorization is the owner's permission for the host to merge in a sandboxed writer's
// place: for one pull request, or standing for a repository or writer runtime. Rows are never
// deleted, so each one records who granted and who withdrew it.
type MergeAuthorization struct {
	ID    string `json:"id"`
	Scope string `json:"scope"`
	// Subject is the PR URL, repository ID or writer runtime.
	Subject string `json:"subject"`
	// Head is the PR's reviewed head when the owner allowed that PR; nil for standing choices.
	Head        *string `json:"head"`
	GrantedBy   string  `json:"granted_by"`
	GrantedAt   string  `json:"granted_at"`
	WithdrawnBy *string `json:"withdrawn_by"`
	WithdrawnAt *string `json:"withdrawn_at"`
}

// MergeRequest is a writer's request that the host merge one exact head.
type MergeRequest struct {
	ID              string  `json:"id"`
	ExecutionID     string  `json:"execution_id"`
	ItemID          string  `json:"item_id"`
	PRURL           string  `json:"pr_url"`
	Head            string  `json:"head"`
	Status          string  `json:"status"`
	AuthorizationID *string `json:"authorization_id"`
	CaptainID       *string `json:"captain_id"`
	MergeCommit     *string `json:"merge_commit"`
	Reason          *string `json:"reason"`
	RequestedAt     string  `json:"requested_at"`
	UpdatedAt       string  `json:"updated_at"`
}
