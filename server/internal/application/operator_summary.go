package application

import (
	"encoding/json"

	"github.com/caltseng/phalanx/server/internal/storage"
)

type OperatorSummary struct {
	Soak                     *Soak                `json:"quarantine_soak,omitempty"`
	ID                       string               `json:"id"`
	ItemID                   string               `json:"item_id"`
	Version                  int64                `json:"version"`
	Title                    string               `json:"title"`
	Goal                     *string              `json:"goal"`
	Priority                 string               `json:"priority"`
	Label                    *string              `json:"label"`
	Target                   Target               `json:"target"`
	TargetBranch             *string              `json:"target_branch"`
	PublicationMode          *PublicationMode     `json:"publication_mode"`
	RepositoryID             string               `json:"repository_id"`
	CreatedAt                string               `json:"created_at"`
	ItemCreatedAt            string               `json:"item_created_at"`
	ItemActiveStartedAt      *string              `json:"item_active_started_at"`
	ActiveStartedAt          *string              `json:"active_started_at"`
	ActiveAgeSeconds         *int64               `json:"active_age_seconds"`
	StageStartedAt           *string              `json:"stage_started_at"`
	Stage                    string               `json:"stage"`
	Status                   string               `json:"status"`
	RevisionRound            int64                `json:"revision_round"`
	LastAdvancedAt           string               `json:"last_advanced_at"`
	LastProgressAt           string               `json:"last_progress_at"`
	WaitReason               *string              `json:"wait_reason"`
	Pickup                   *PickupDecision      `json:"pickup"`
	BlockedPrerequisiteCount int64                `json:"blocked_prerequisite_count"`
	BlockedBy                []string             `json:"blocked_by"`
	Dependencies             []operatorDependency `json:"dependencies"`
	StrandedDependencies     []unmet              `json:"stranded_dependencies,omitempty"`
	ResumeTrigger            *string              `json:"resume_trigger"`
	FinalizationStalled      bool                 `json:"finalization_stalled,omitempty"`
	NextAction               *string              `json:"next_action"`
	NextStep                 *operatorNextStep    `json:"next_step"`
	Dispatch                 *operatorDispatch    `json:"dispatch"`
	RetryAtMS                *int64               `json:"retry_at_ms"`
	ReadySince               *string              `json:"ready_since"`
	StageOwner               *string              `json:"stage_owner"`
	WaitSince                *string              `json:"wait_since"`
	WaitAgeSeconds           *int64               `json:"wait_age_seconds"`
	PrimaryPRURL             *string              `json:"primary_pr_url"`
	PR                       *operatorPR          `json:"pr"`
	DuplicateCount           *storage.Number      `json:"duplicate_count"`
	ClosedAt                 *string              `json:"closed_at"`
	Outcome                  *string              `json:"outcome"`
	Cancellation             *cancellation        `json:"cancellation,omitempty"`
	Output                   *operatorOutput      `json:"output"`
	ResolvedFlakyFlag        *string              `json:"resolved_flaky_flag,omitempty"`
	OutputRevision           *Revision            `json:"output_revision"`
	Delivery                 *operatorDelivery    `json:"delivery"`
	Deployment               json.RawMessage      `json:"deployment"`
	Writer                   *operatorWriter      `json:"writer"`
	Handoff                  *handoffView         `json:"handoff,omitempty"`
	*OperatorBrief
}

// operatorNextStep explains an open execution's current wait in plain language for people.
type operatorNextStep struct {
	Summary string        `json:"summary"`
	Action  string        `json:"action"`
	Actor   operatorActor `json:"actor"`
	Since   *string       `json:"since"`
}

// operatorActor is who must act next: owner, captain, writer, prerequisite, github or server.
type operatorActor struct {
	Kind      string       `json:"kind"`
	Name      string       `json:"name"`
	URL       *string      `json:"url"`
	Session   *SessionLink `json:"session_link"`
	CaptainID *string      `json:"captain_id"`
}

// operatorDispatch ranks an eligible queued execution the way Captains pick up work.
type operatorDispatch struct {
	Position int `json:"position"`
	Of       int `json:"of"`
}

type cancellation struct {
	Reason       string                `json:"reason"`
	Category     string                `json:"reason_category,omitempty"`
	GroupReason  string                `json:"group_reason,omitempty"`
	SupersededBy []operatorReplacement `json:"superseded_by,omitempty"`
}

type operatorReplacement struct {
	ItemID string `json:"item_id"`
	Title  string `json:"title"`
}

type OperatorBrief struct {
	AcceptanceCriteria any `json:"acceptance_criteria"`
	ContextLinks       any `json:"context_links"`
}

type operatorPR struct {
	URL       *string         `json:"url"`
	Number    *storage.Number `json:"number"`
	State     *string         `json:"state"`
	Draft     *bool           `json:"draft"`
	HeadSHA   *string         `json:"head_sha"`
	HeadCI    *string         `json:"head_ci"`
	Additions *storage.Number `json:"additions"`
	Deletions *storage.Number `json:"deletions"`
}

type operatorOutput struct {
	Kind string `json:"kind"`
	URL  string `json:"url"`
}

type operatorDelivery struct {
	Merged      bool    `json:"merged"`
	MergeCommit *string `json:"merge_commit"`
	MergeMethod *string `json:"merge_method"`
	MergedAt    *string `json:"merged_at"`
}

type operatorWriter struct {
	Name                string      `json:"name"`
	ID                  *string     `json:"id"`
	State               *string     `json:"state"`
	Runtime             *string     `json:"runtime"`
	EndedAt             *string     `json:"ended_at"`
	CaptainID           *string     `json:"captain_id"`
	SessionID           *string     `json:"session_id"`
	SessionURL          *string     `json:"session_url"`
	LastProgressAt      *string     `json:"last_progress_at"`
	SessionLink         SessionLink `json:"session_link"`
	ProgressNote        *string     `json:"progress_note"`
	Nonce               *string     `json:"nonce"`
	CreatedAt           *string     `json:"created_at"`
	ConfirmedAt         *string     `json:"confirmed_at"`
	AbandonedAt         *string     `json:"abandoned_at"`
	Building            bool        `json:"building"`
	BuildingRequestedAt *string     `json:"building_requested_at"`
	BuildingBlocked     bool        `json:"building_blocked"`
	SessionAvailability string      `json:"session_availability"`
}
