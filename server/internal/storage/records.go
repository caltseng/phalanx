package storage

import (
	"encoding/json"
	"fmt"
	"strconv"
)

type Archive struct {
	SessionID  string `json:"session_id"`
	Outcome    string `json:"outcome"`
	Reason     string `json:"reason"`
	ReportedBy string `json:"reported_by"`
	UpdatedAt  string `json:"updated_at"`
}

type ArchiveWriter struct {
	ID          string  `json:"id"`
	ItemID      string  `json:"item_id"`
	ExecutionID string  `json:"execution_id"`
	EndedAt     *string `json:"ended_at"`
	ItemActive  bool    `json:"-"`
}

type UsageBackfillRow struct {
	WriterID, ItemID, ExecutionID, SessionID, CreatedAt, EndedAt string
	Runtime                                                      string
	Observation, ArchiveOutcome                                  *string
}

type UsageBackfillFilter struct {
	Runtimes      []string
	PendingStatus string
	Limit         int
}

type Captain struct {
	ID, SessionRef, CharterRevision, State, CreatedAt, HeartbeatAt string
	PickupJSON, FocusJSON, SessionsJSON                            string
	ParentID, HandoffNote, EndingAt                                *string
	WakeCount, ReinforcedInterval                                  int64
	CompactionCount                                                *int64
	RegistryRemovalJSON                                            *string
	// WakeJSON is the idle wake declared with the current heartbeat, if any.
	WakeJSON          *string
	WakeWatermarkJSON *string
}

type CaptainBriefing struct {
	CaptainID, UpdatedAt                      string
	AcknowledgedRevision, IssuedRevision      int64
	AcknowledgedAuthority, AcknowledgedDigest *string
	AcknowledgedSnapshotJSON                  *string
	PendingRevision                           *int64
	PendingAuthority, PendingDigest           *string
	PendingSnapshotJSON, PendingPayloadJSON   *string
	PendingFull                               bool
}

// CaptainWakeScope receipts bind a declared idle wake to the exact heartbeat that carried it.
const CaptainWakeScope = "captain-wake"

// CaptainWakeWatermarkScope stores the last wake separately from heartbeat schedules.
const CaptainWakeWatermarkScope = "captain-wake-watermark"

// CaptainWakeKey identifies the captain-wake receipt for one heartbeat.
func CaptainWakeKey(id, heartbeatAt string) string { return id + "@" + heartbeatAt }

// ItemHandoffScope receipts hold each execution's latest owner handoff, keyed by execution ID.
const ItemHandoffScope = "item-handoff"

type CaptainIntent struct {
	WriterID    string `json:"writer_id"`
	ItemID      string `json:"item_id"`
	ExecutionID string `json:"execution_id"`
	Nonce       string `json:"nonce"`
	CreatedAt   string `json:"created_at"`
}

type EndedCaptainWriter struct {
	ID             string  `json:"id"`
	ItemID         string  `json:"item_id"`
	ExecutionID    string  `json:"execution_id"`
	SessionID      *string `json:"session_id"`
	EndedAt        *string `json:"ended_at"`
	EndReason      *string `json:"end_reason"`
	ArchiveOutcome *string `json:"archive_outcome"`
	ArchiveReason  *string `json:"archive_reason"`
}

type CaptainDetails struct {
	OpenIntents            []CaptainIntent      `json:"open_intents"`
	Successors             []string             `json:"successors"`
	CleanupPending         int64                `json:"cleanup_pending"`
	EndedWriters           []EndedCaptainWriter `json:"ended_writers"`
	HasHistoricalSuccessor bool                 `json:"-"`
}

// OpenCaptainWriter is a writer row a Captain still owns: an unconfirmed launch intent or a
// confirmed writer that has not ended.
type OpenCaptainWriter struct {
	ID          string `json:"id"`
	ItemID      string `json:"item_id"`
	ExecutionID string `json:"execution_id"`
	Confirmed   bool   `json:"confirmed"`
	Abandoned   bool   `json:"abandoned"`
}

type CaptainInventory struct {
	Session, SessionsJSON string
}

// CaptainInventoryVersion changes whenever the Captain's stored inventory is rewritten.
type CaptainInventoryVersion struct {
	ID, Session, Version string
}

type Dependency struct {
	Link
	ExecutionID  *string
	State        *string
	ReportExists bool
}

type FlagRecord struct {
	Kind, ItemID, ExecutionID, CaptainID string
	Reason, Recovery, FirstSeen          string
	UpdatedAt                            string
	NotifyOwner                          bool
}

type FlagWriter struct {
	WriterRecord
	LastAdvancedAt string
	DeliveryHeld   bool
}

type QueueProjection struct {
	ID, ItemID, RepositoryID, Stage, StateJSON, CreatedAt string
	ReadySince, RetryAt                                   *int64
	DependencyWait                                        *string
}

type CaptainHold struct{ ExecutionID, CaptainID, Reason string }

type SessionReference struct{ Reference, Runtime string }

// AppSessionKept starts the receipt of a Claude desktop app session that stays open because archiving
// it may remove its worktree. phalanx/claude_close.py writes it only after the preservation check passes.
const AppSessionKept = "Desktop app session kept open: "

type UnresolvedArchive struct{ SessionID, Outcome, Reason, UpdatedAt string }

type ActiveWorkProjection struct {
	ID, ItemID, Stage, Status, StateJSON, StartedAt string
	WriterID, CaptainID, SessionID                  *string
	LastProgressAt, ProgressNote                    *string
	ActionCaptainID, Action, ActionCreatedAt        *string
	ActionReason                                    *string
	// Held marks an execution parked on a recorded external hold.
	Held bool
}

type IssueClosureCandidate struct {
	ItemID      string `json:"item_id"`
	ExecutionID string `json:"execution_id"`
}

type ObservationProjection struct {
	ItemID, ExecutionID, StateJSON, ClosedAt, ObservedAt, LastObservedAt string
	ObservationJSON                                                      string
	HandoffHead, CheckedAt, FailuresJSON                                 *string
}

type ReconcilerHeartbeat struct{ RunnerID, LastSeen string }

type DisplayTitle struct {
	ItemID    string  `json:"item_id"`
	Revision  int64   `json:"revision"`
	Title     *string `json:"title"`
	ChangedBy *string `json:"changed_by"`
	CreatedAt *string `json:"created_at"`
}

type TimelineEvent struct {
	Version   int64           `json:"version"`
	Event     string          `json:"event"`
	AttemptID *string         `json:"attempt_id"`
	CreatedAt string          `json:"created_at"`
	Details   json.RawMessage `json:"details"`
	State     json.RawMessage `json:"state"`
}

type ReviewVerdict struct {
	Verdict      string `json:"verdict"`
	ReviewerType string `json:"reviewer_type"`
	ReviewerID   string `json:"reviewer_id"`
}

type ReviewReceipt struct {
	Version                    int64
	RecordedAt, Verdict, Scope string
}

type InboxEntry struct {
	ItemID       string          `json:"item_id"`
	ExecutionID  string          `json:"execution_id"`
	Stage        string          `json:"stage"`
	Version      int64           `json:"version"`
	WaitingSince string          `json:"waiting_since"`
	Wait         json.RawMessage `json:"wait"`
	Question     json.RawMessage `json:"question"`
}

type FinalizationJob struct {
	ExecutionID   string
	IntentVersion int64
	Failures      int64
}

// Number retains integer/real identity at the JSON boundary.
type Number json.Number

type CancellationEvent struct {
	ExecutionID, ItemID, Details string
	Version                      int64
}

// FlagSubject names the work behind an execution's flags.
type FlagSubject struct {
	ExecutionID, RepositoryID string
	Goal, DisplayTitle, PRURL *string
}

type OperatorItemTitle struct {
	ItemID             string
	Goal, DisplayTitle *string
	// DependencyWait and PRURL describe the item's current execution, so blocker chains can be followed.
	DependencyWait, PRURL *string
}

type OperatorRow struct {
	ID, ItemID, CreatedAt, UpdatedAt, Stage, Status, StateJSON string
	Version                                                    int64
	RetryAt, ReadySince                                        *int64
	HandoffHead                                                *string
	ItemCreatedAt, RepositoryID                                string
	Label, Goal, DisplayTitle, DependencyWait, TargetBranch    *string
	QueuePriority                                              int64
	LastAdvancedAt                                             string
	WaitSince, ActiveStartedAt, ItemActiveStartedAt            *string
	RevisionRound                                              int64
	PRURL, PRState, PRHeadSHA, PRCI, PRCIHeadSHA               *string
	PRNumber, PRAdditions, PRDeletions, DuplicateCount         *Number
	PRDraft, PRMerged                                          *bool
	PRConflict                                                 bool
	BlockedCount                                               int64
	WriterID, WriterState, WriterRuntime, WriterCaptainID      *string
	WriterSessionID, WriterSessionURL, WriterProgressAt        *string
	WriterProgressNote, WriterEndedAt, WriterNonce             *string
	WriterCreatedAt, WriterConfirmedAt, WriterAbandonedAt      *string
	WriterBuilding                                             *bool
	BuildingRequestedAt, DeploymentJSON, StageOwner            *string
	CancellationJSON                                           *string
	FinalizationStalled                                        bool
}

type QuarantineWait struct {
	ItemID, ExecutionID, StateJSON string
}

type OperatorOpenCount struct {
	Status                       string
	Blocked, FinalizationStalled bool
	// Stopping marks an execution that is ending, including one saving its final record.
	Stopping    bool
	WaitTrigger string
	Count       int64
}

type OperatorPrerequisite struct {
	ItemID                   string
	Title, Milestone, Reason *string
}

type OperatorEvent struct {
	Version    int64   `json:"version"`
	Event      string  `json:"event"`
	CreatedAt  string  `json:"created_at"`
	AttemptID  *string `json:"attempt_id"`
	Stage      *string `json:"stage"`
	Status     *string `json:"status"`
	FromStage  *string `json:"from_stage"`
	Reason     *string `json:"reason"`
	AnsweredBy *string `json:"answered_by"`
	Details    *string `json:"-"`
}

// OperatorCursor is an operator keyset position. Rank is set only for open
// executions (0 waiting for input, 1 otherwise).
type OperatorCursor struct {
	Rank      *int64
	Stamp, ID string
}

// OperatorEventCursor is a timeline keyset position.
type OperatorEventCursor struct {
	Version int64
	Stamp   string
}

// OperatorDeadlines holds the latest passed time boundaries that change
// operator projections without a stored write.
type OperatorDeadlines struct {
	Retry, Ready             *int64
	Launch, Closed, Building *string
}

type MusterWriter struct {
	CaptainID      string  `json:"captain_id"`
	ExecutionID    string  `json:"execution_id"`
	ID             string  `json:"id"`
	ItemID         string  `json:"item_id"`
	LastProgressAt *string `json:"last_progress_at"`
	SessionID      *string `json:"session_id"`
	SessionURL     *string `json:"session_url"`
	State          string  `json:"state"`
}

type ScoutNeed struct {
	AuthorID      *int64  `json:"author_id"`
	AuthorLogin   *string `json:"author_login"`
	DecidedAt     *string `json:"decided_at"`
	DecidedBy     *string `json:"decided_by"`
	Decision      *string `json:"decision"`
	Fingerprint   string  `json:"fingerprint"`
	Number        int64   `json:"number"`
	ObservedAt    string  `json:"observed_at"`
	Reason        string  `json:"reason"`
	RepositoryID  string  `json:"repository_id"`
	ResumeTrigger string  `json:"resume_trigger"`
	URL           string  `json:"url"`
}

type DeploymentRetirement struct {
	ExecutionID, ItemID, Payload string
}

type Repository struct {
	ID        string `json:"id"`
	Remote    string `json:"remote"`
	CreatedAt string `json:"created_at"`
}

type Receipt struct {
	Digest   string
	Response string
}

type Item struct {
	ID           string
	RepositoryID string
	Request      string
	CreatedAt    string
}

type Execution struct {
	ID                string          `json:"id"`
	PreviousID        *string         `json:"previous_id"`
	Version           int64           `json:"version"`
	CreatedAt         string          `json:"created_at"`
	UpdatedAt         string          `json:"updated_at"`
	State             json.RawMessage `json:"state"`
	ReadySince        *int64          `json:"ready_since_ms"`
	RetryAt           *int64          `json:"retry_at_ms"`
	RetryCount        int64           `json:"retry_count"`
	UnmetDependencies json.RawMessage `json:"unmet_dependencies"`
}

type Link struct {
	UpstreamID string `json:"upstream_id"`
	Milestone  string `json:"milestone"`
}

type Reply struct {
	Version    int64  `json:"version"`
	CreatedAt  string `json:"created_at"`
	Answer     string `json:"answer"`
	AnsweredBy string `json:"answered_by"`
}

type Writer struct {
	ID          string
	ItemID      string
	ExecutionID string
}

type ScoutConfiguration struct {
	ID, Revision, CadenceMinutes  int64
	Enabled                       bool
	AuthorLogin, DueAt, ChangedBy *string
	UpdatedAt                     *string
	AuthorID                      *int64
	RepositoriesJSON              string
}

type ScoutPass struct {
	ID              string  `json:"id"`
	Revision        int64   `json:"revision"`
	State           string  `json:"state"`
	RepositoryIndex int64   `json:"repository_index"`
	Page            int64   `json:"page"`
	StartedAt       string  `json:"started_at"`
	CompletedAt     *string `json:"completed_at"`
	ClaimID         *string `json:"claim_id"`
	CaptainID       *string `json:"captain_id"`
	LeaseUntil      *string `json:"lease_until"`
	RetryAt         *string `json:"retry_at"`
	FailureKind     *string `json:"failure_kind"`
	FailureStatus   *int64  `json:"failure_status"`
	Failures        int64   `json:"failures"`
	CountsJSON      string  `json:"counts_json"`
}

// ScoutCursor is a repository's next GitHub listing request.
type ScoutCursor struct {
	Since string
	Page  int64
}

type ScoutSource struct {
	RepositoryID  string  `json:"repository_id"`
	Number        int64   `json:"number"`
	URL           string  `json:"url"`
	AuthorLogin   *string `json:"author_login"`
	AuthorID      *int64  `json:"author_id"`
	Fingerprint   string  `json:"fingerprint"`
	IssueState    string  `json:"issue_state"`
	State         string  `json:"state"`
	Reason        string  `json:"reason"`
	ItemID        *string `json:"item_id"`
	Decision      *string `json:"decision"`
	DecidedBy     *string `json:"decided_by"`
	DecidedAt     *string `json:"decided_at"`
	ObservedBy    string  `json:"observed_by"`
	ObservedAt    string  `json:"observed_at"`
	ResumeTrigger string  `json:"resume_trigger"`
}

type HistoricalIssueItem struct{ ID, Request string }

type ScoutImport struct {
	RepositoryID         string
	Number               int64
	URL, ItemID, Request string
}

type UsageRecord struct {
	Sequence                  int64
	ObservedAt                string
	SnapshotJSON, FailureJSON *string
}

type UsageProjectionRow struct {
	WriterID, ExecutionID, Runtime, CreatedAt string
	SessionID, EndedAt                        *string
	SnapshotJSON, FailureJSON                 *string
	Bindings                                  int64
}

type WriterRecord struct {
	ID, ExecutionID, ItemID, CaptainID, Runtime, Nonce, TokenDigest, State, CreatedAt string
	ReplacedID, AttemptID, SessionID, SessionURL                                      *string
	ConfirmedAt, AbandonedAt, StateReportedAt, LastProgressAt, ProgressNote           *string
	EndedAt, EndReason, BuildingRequestedAt                                           *string
	Building                                                                          bool
	CapacityRevision                                                                  int64
}

type LatestUsage struct {
	Sequence         int64           `json:"sequence"`
	Snapshot         json.RawMessage `json:"snapshot"`
	AcquisitionError json.RawMessage `json:"acquisition_error"`
}

type DispatchSettings struct {
	Paused               bool                  `json:"paused"`
	PausedScopes         []DispatchPause       `json:"paused_scopes"`
	MaxWriters           int64                 `json:"max_writers"`
	ActiveWriters        int64                 `json:"active_writers"`
	MaxBuildingWriters   int64                 `json:"max_building_writers"`
	BuildingWriters      int64                 `json:"building_writers"`
	DeliveringWriters    int64                 `json:"delivering_writers"`
	BuildingReservations []BuildingReservation `json:"building_reservations"`
	// QuotaPausePercent is the owner threshold of remaining quota at or below which a
	// fresh observation pauses its scope; nil disables proactive quota pauses.
	QuotaPausePercent *int64          `json:"quota_pause_percent"`
	Quotas            []ProviderQuota `json:"quotas"`
}

type BuildingReservation struct {
	WriterID    string `json:"writer_id"`
	RequestedAt string `json:"requested_at"`
	AgeSeconds  int64  `json:"age_seconds"`
	Slots       int64  `json:"slots"`
}

// ProviderQuota is the latest quota observation a Captain reported for its runtime
// and account. AppliedPause is the scoped pause reason quota monitoring applied, if any.
type ProviderQuota struct {
	Runtime      string          `json:"runtime"`
	Account      string          `json:"account"`
	CaptainID    string          `json:"captain_id"`
	ObservedAt   string          `json:"observed_at"`
	ReportedAt   string          `json:"reported_at"`
	Snapshot     json.RawMessage `json:"snapshot"`
	AppliedPause *string         `json:"applied_pause"`
	// AgeSeconds and Stale are read-time freshness of ObservedAt, never stored.
	AgeSeconds *int64 `json:"age_seconds"`
	Stale      bool   `json:"stale"`
}

// DispatchPause pauses new dispatch for one Captain runtime; an empty Account
// covers every account of that runtime. A nil ResumeAt lasts until the owner resumes.
type DispatchPause struct {
	Runtime  string  `json:"runtime"`
	Account  string  `json:"account"`
	Reason   string  `json:"reason"`
	PausedAt string  `json:"paused_at"`
	ResumeAt *string `json:"resume_at"`
}

func (n *Number) Scan(value any) error {
	switch value := value.(type) {
	case int64:
		*n = Number(strconv.FormatInt(value, 10))
	case float64:
		*n = Number(strconv.FormatFloat(value, 'e', -1, 64))
	default:
		return fmt.Errorf("Stored PR metric is not numeric: %T", value)
	}
	return nil
}

func (n Number) MarshalJSON() ([]byte, error) {
	return json.Marshal(json.Number(n))
}
