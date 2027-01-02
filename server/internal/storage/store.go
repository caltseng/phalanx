// Package storage defines the backend-neutral typed persistence contract.
package storage

import (
	"context"
)

type Store interface {
	// Callbacks run exactly once within one consistent snapshot or atomic write.
	// A callback error aborts the transaction. Success is returned only after
	// commit; an uncertain write commit returns *UnknownCommit, never a retry.
	// Implementations retain admission and physical ownership through cleanup,
	// roll back on errors/panics and preserve caller cancellation.
	Read(context.Context, func(Tx) error) error
	Write(context.Context, func(Tx) error) error
	Health(context.Context) error
}

// Tx is valid only during its Store callback. It exposes records and atomic
// persistence operations, never SQL or lifecycle decisions.
type Tx interface {
	Archive(sessionID string) (*Archive, error)
	ArchiveWriters(sessionID string) ([]ArchiveWriter, error)
	ArchiveUsageBackfill(sessionID string, filter UsageBackfillFilter) ([]UsageBackfillRow, error)
	CaptainUsageBackfill(captainIDs []string, filter UsageBackfillFilter) (map[string][]UsageBackfillRow, error)
	RecordArchive(sessionID, outcome, reason, reportedBy, now string) error
	Captain(id string) (Captain, error)
	CaptainBriefing(id string) (CaptainBriefing, error)
	SaveCaptainBriefing(briefing CaptainBriefing) error
	Captains(limit int, inventories bool) ([]Captain, error)
	AllCaptains() ([]Captain, error)
	OpenCaptainsBySession(sessionRef string) ([]Captain, error)
	InsertCaptain(id, reference, revision, pickup, now string, parentID *string) error
	CaptainPickup(id, pickup string) error
	RefreshCaptainHeartbeat(id, previous, now string) error
	CaptainHeartbeat(id, revision, state, focus, sessions, now string, wake int64, handoff, ending *string, compaction *int64) error
	CaptainReinforcement(id string, interval int64) error
	CaptainHasOpenWriters(id string) (bool, error)
	OpenCaptainWriters(id string) ([]OpenCaptainWriter, error)
	TransferCaptainWriters(from, to string) error
	AssignWriterCaptain(writerID, captainID string) error
	OpenItemHandoffs() (map[string]string, error)
	AbandonCaptainIntents(id, now string) error
	EndCaptain(id, note, now string) error
	InsertCaptainAction(id, executionID, captainID string, version int64, action, reason, now string) error
	CaptainDetailsBatch(captainIDs []string, endedWriters bool) (map[string]CaptainDetails, error)
	CaptainInventories() ([]CaptainInventory, error)
	CaptainInventoryVersions() ([]CaptainInventoryVersion, error)
	CaptainInventoriesByID(ids []string) (map[string]string, error)
	Dependencies(itemID string) ([]Dependency, error)
	UpdateDependencyWait(executionID string, wait *string, nowMS int64) error
	DependencyWaitPresent(executionID string) (bool, error)
	DependentItems(upstreamID, cursor string, limit int) ([]string, error)
	QueuedExecution(itemID string) (string, error)
	ScheduleDependencyRefresh(upstreamID string, cursor *string, nowNS int64) error
	StartDependencyAudit() error
	DependencyAuditCursor() (*string, error)
	DependencyAuditItems(cursor string, limit int) ([]string, error)
	SetDependencyAuditCursor(cursor *string) error
	HasDependencyJobs() (bool, bool, error)
	FirstDependencyJob() (string, string, error)
	EarliestFinalization() (*int64, error)
	MaintenanceWake() (MaintenanceWake, error)
	SaveMaintenanceWake(MaintenanceWake) error
	StoredFlags(executionID string) ([]FlagRecord, error)
	RaiseFlag(row FlagRecord) (FlagRecord, error)
	ClearFlag(kind, itemID, executionID, captainID string) (bool, error)
	FlagWriters(executionID string) ([]FlagWriter, error)
	QuarantineWaits(executionID string) ([]QuarantineWait, error)
	OverdueQueue(cutoffMS int64) ([]QueueProjection, error)
	VisitOverdueQueue(cutoffMS int64, visit func(QueueProjection) (bool, error)) error
	VisitOperatorReadyQueue(cutoffMS int64, after *OperatorCursor, visit func(QueueProjection) (bool, error)) error
	VisitDispatchQueue(cutoffMS int64, visit func(QueueProjection) (bool, error)) error
	ActiveCaptainHolds() ([]CaptainHold, error)
	OldestOpenWork() (*string, error)
	RegisteredSessionReferences() ([]SessionReference, error)
	ArchivedSessions(sessionIDs []string) (map[string]bool, error)
	UnresolvedArchives(limit int) ([]UnresolvedArchive, error)
	ActiveOverdue(cutoff, executionID string) ([]ActiveWorkProjection, error)
	ObservationProjections(executionID string) ([]ObservationProjection, error)
	ReconcilerHeartbeats() ([]ReconcilerHeartbeat, error)
	Execution(itemID, executionID string) (Execution, error)
	Executions(itemID string) ([]Execution, error)
	Title(itemID string) (DisplayTitle, error)
	InsertTitle(itemID string, revision int64, title *string, now string) error
	Draft(executionID, revision string) (string, error)
	Timeline(executionID string) ([]TimelineEvent, error)
	Inbox(limit int, afterTime, afterID string) ([]InboxEntry, error)
	UpdateExecution(id string, version int64, state, now string, readySince, retryAt *int64, retryCount int64) error
	RecordHistory(id string, version int64, attemptID *string, event, details, state, now string) error
	AppendAuditEvent(row Execution, event, details, now string) error
	MergeFlagReviewed(executionID, kind string) (bool, error)
	IndependentReviewRequired(executionID string) (bool, error)
	IndependentReviewApproved(executionID, prURL, head string, before *string) (bool, error)
	LatestIndependentReview(executionID, prURL, head string) (*ReviewVerdict, error)
	IndependentReviewReceipt(executionID, prURL, head, reviewerType, reviewerID, source string) (*ReviewReceipt, error)
	IndependentReviewChanged(executionID, prURL, head, start, end string, approved bool) (bool, error)
	HistoryDetails(id string, version int64) (string, error)
	// StopIntentDetails returns the latest event's details, skipping a host merge recorded after the stop.
	StopIntentDetails(id string) (string, error)
	InputWaitDetails(id string, version int64) (string, error)
	CancellationEvents(after CancellationEvent, limit int) ([]CancellationEvent, error)
	BackfillCancellation(event CancellationEvent, details string) error
	HasOutstandingWork(executionID string) (bool, error)
	EndWriters(executionID, reason, now string) error
	EnqueueFinalization(executionID string, version int64) error
	DueFinalization(executionID string, now int64) (FinalizationJob, error)
	DueFinalizations(now int64, limit int) ([]string, error)
	NextMaintenanceDue() (*int64, error)
	ExecutionItem(executionID string) (string, error)
	RecordFinalizationFailure(executionID string, failures int64, due *int64) error
	RetryFinalization(executionID string) (bool, error)
	DeleteFinalization(executionID string) error
	Report(executionID string) (string, error)
	ExecutionStatus(executionID string) (string, error)
	InsertReport(executionID, markdown string) error
	AttemptCounts(executionID string) (string, error)
	AttemptStageExists(executionID, stage string) (bool, error)
	FinalizationSavepoint(perform func() error) error
	OperatorOpenPage(after, through *OperatorCursor, size int, filter OperatorFilter) ([]OperatorRow, error)
	OperatorOpenCandidates(after *OperatorCursor, size int) ([]OperatorCursor, error)
	OperatorClosedPage(after, through *OperatorCursor, size int, filter OperatorFilter) ([]OperatorRow, error)
	OperatorClosedCandidates(after *OperatorCursor, floor *string, size int) ([]OperatorCursor, error)
	OperatorCurrentItem(itemID string) (OperatorRow, error)
	OperatorExecution(executionID string) (OperatorRow, error)
	OperatorItemTitles(ids []string) ([]OperatorItemTitle, error)
	FlagSubjects(executionIDs []string) ([]FlagSubject, error)
	OperatorGroupExists(label string) (bool, error)
	OperatorGroup(label string, after *OperatorCursor, limit int) ([]OperatorRow, error)
	OperatorBrief(itemID string) (*string, *string, error)
	OperatorDeadlines(nowMS int64, launchCutoff, closedCutoff, buildingCutoff string) (OperatorDeadlines, error)
	OperatorChangeToken() (string, error)
	OperatorOpenCounts() ([]OperatorOpenCount, error)
	OperatorClosedCounts(cutoff string) (map[string]int64, error)
	OperatorOldestQueue(nowMS int64) (*int64, error)
	OperatorRelatives(executionID string) (*string, *string, error)
	OperatorPrerequisites(executionID string) ([]OperatorPrerequisite, error)
	OperatorQuestion(executionID string, version int64) (*string, error)
	OperatorEvents(executionID string, after *OperatorEventCursor, limit int) ([]OperatorEvent, error)
	IssueClosureCandidates(repositoryID, after, claimedAfter string, limit int) ([]IssueClosureCandidate, error)
	IssueClosureFirstPages(repositoryIDs []string, claimedAfter string, limit int) (map[string][]IssueClosureCandidate, error)
	LatestIssueClosure(executionID string) (event, details, createdAt string, err error)
	MusterWriters() ([]MusterWriter, error)
	LatestObservationTime(executionID string) (*string, error)
	HasObservedPRMerge(executionID, prURL string) (bool, error)
	HasObservedOffBasePRMerge(executionID, prURL string) (bool, error)
	HasObservedExactPRMerge(executionID, prURL, head, mergeCommit string) (bool, error)
	RecordObservation(executionID, url, head, digest string, version int64, stamp, payload string) (bool, error)
	HasObservedHead(executionID, head string) (bool, error)
	HasLocalChecks(executionID, head string) (bool, error)
	RecordLocalChecks(executionID, head string, version int64, stamp, failures string) (bool, error)
	WriterReworkOutstanding(executionID string) (bool, error)
	ReconcilerHeartbeat(runnerID, now string) error
	RetireReconciler(runnerID string) (bool, error)
	DeploymentRetirements(repositoryID string, name *string) ([]DeploymentRetirement, error)
	Repository(id string) (Repository, error)
	Register(id, remote, now string) error
	Repositories() ([]Repository, error)
	Receipt(scope, key string) (Receipt, error)
	SaveReceipt(scope, key, digest, response string) error
	// ReplaceReceiptResponse swaps a receipt's response only while it still
	// holds previous; any other state is an error.
	ReplaceReceiptResponse(scope, key, previous, response string) error
	Item(id string) (Item, error)
	ItemIDRange(first, last string) ([]string, error)
	InsertItem(item Item) error
	CurrentExecution(id string) (Execution, error)
	InsertExecution(id, itemID, state, details, now, repository string, priority int, readySince int64, previousID *string) error
	Links(itemID string) ([]Link, error)
	InsertLink(itemID string, link Link) error
	DependenciesByItem(itemIDs []string) (map[string][]Dependency, error)
	Cycle(upstream, itemID string) (bool, error)
	LatestReply(executionID string) (*Reply, error)
	Writer(tokenDigest string) (Writer, error)
	InsertDraft(executionID, revision, markdown string) error
	DraftExists(executionID, revision string) (bool, error)
	PreviousMergedPR(itemID, executionID, url string) (bool, error)
	ReworkCounts(executionID, findings string) (int64, int64, error)
	RepeatedReportRework(executionID, revision string, findings *string, rounds int) (bool, error)
	ScoutConfiguration() (ScoutConfiguration, error)
	LatestScoutPass() (*ScoutPass, error)
	LastCompletedScoutAt() (*string, error)
	OpenScoutPass() (*ScoutPass, error)
	ScoutPass(id string) (*ScoutPass, error)
	ConfigureScout(enabled bool, cadence int64, author string, authorID int64, repositories, changedBy, now string, preservePass, resetCursors bool) error
	ScoutSourceCounts(repositories string) (map[string]int64, error)
	InsertScoutPass(id string, revision int64, now string) error
	ExpiredScoutPage(id string) error
	ClaimScoutPage(id string, page int64, claimID, captainID, lease string) error
	// ScoutCursor is nil until a repository's first page is recorded.
	ScoutCursor(repositoryID string) (*ScoutCursor, error)
	SetScoutCursor(repositoryID, since string, page int64) error
	// ScoutApproved lists owner-approved issues awaiting a fresh observation.
	ScoutApproved(repositoryID string, limit int) ([]int64, error)
	// ScoutUnlinked lists open, undeclined issues without a work item.
	ScoutUnlinked(repositoryID string) ([]int64, error)
	// ScoutIntakeItems maps the given intake keys (a JSON list) to their existing items.
	ScoutIntakeItems(keys, repositoryID string) (map[string]string, error)
	ScoutSource(repositoryID string, number int64) (*ScoutSource, error)
	ScoutIntakeItem(key, repositoryID string) (*string, error)
	HistoricalIssueItems(repositoryID, repository string, number int64) ([]HistoricalIssueItem, error)
	ScoutImports() ([]ScoutImport, error)
	RecordScoutSource(source ScoutSource) error
	CompleteScoutPage(id string, repositoryIndex, page int64, counts, state string, completedAt *string) error
	ScoutApprovalDuringPass(startedAt string) (bool, error)
	ScoutDueAt(due string) error
	ScoutFailure(id, kind string, status *int64, retry string) error
	ScoutDecision(repositoryID string, number int64, fingerprint, decision, now string) error
	ScoutNeedsOwner(repositories string, limit int) ([]ScoutNeed, error)
	ReplaceLinks(itemID string, links []Link) error
	SteerItem(itemID, request string, executionID string, version int64, state, now string, priority int) error
	UpdateItemRequest(itemID, request string) error
	UsageRecord(writerID string) (*UsageRecord, error)
	SaveUsage(writerID string, sequence int64, observedAt string, snapshot, failure *string) error
	UsageProjection(itemID string) ([]UsageProjectionRow, error)
	WriterRecord(id string) (WriterRecord, error)
	WriterIdentityExists(executionID, identity string) (bool, error)
	WriterByNonce(nonce string) (*WriterRecord, error)
	OpenWriterRecord(executionID string) (*WriterRecord, error)
	LatestWriterRecord(executionID string) (*WriterRecord, error)
	InsertWriter(w WriterRecord) error
	RequestBuilding(writerID, now string) error
	GrantBuilding(writerID string) error
	RelinquishBuilding(writerID string) error
	SetHandoff(executionID string, head *string) error
	Handoff(executionID string) (*string, error)
	SetWriterAttempt(writerID string, attemptID *string) error
	InsertAttempt(id, executionID, stage, now string) error
	EndAttempt(id, now string) error
	OpenAttempt(executionID string) (*string, error)
	AttemptActive(id string) (bool, error)
	CurrentAttemptStage(writerID, executionID, attemptID string) (string, error)
	AttemptStage(id string) (string, error)
	Progress(writerID, now string, note *string) error
	EndWriter(writerID, now, reason string) error
	HistoryEventDetails(executionID string, version int64, event string) (*string, error)
	LatestUsage(writerID string) (*LatestUsage, error)
	MergeAuthorization(id string) (*MergeAuthorization, error)
	// ActiveMergeAuthorization returns the owner's permission for one scope, unless withdrawn.
	ActiveMergeAuthorization(scope, subject string) (*MergeAuthorization, error)
	MergeAuthorizations(limit int) ([]MergeAuthorization, error)
	InsertMergeAuthorization(row MergeAuthorization) error
	WithdrawMergeAuthorization(id, by, now string) error
	MergeRequest(id string) (*MergeRequest, error)
	LatestMergeRequest(executionID string) (*MergeRequest, error)
	OpenMergeRequests(executionID string) ([]MergeRequest, error)
	InsertMergeRequest(row MergeRequest) error
	UpdateMergeRequest(row MergeRequest) error
	// DispatchSettings omits scoped pauses whose resume time is at or before now.
	DispatchSettings(now string) (DispatchSettings, error)
	// DispatchPauses returns only the scoped pauses still active at now.
	DispatchPauses(now string) ([]DispatchPause, error)
	BuildingReservations(nowMS int64, cutoff string, slots int64) ([]BuildingReservation, error)
	ActiveWriters() ([]WriterRecord, error)
	ConfirmWriter(writerID, owner, state, now string, sessionID, sessionURL *string, confirming, abandon, stateReported bool) error
	UpdateDispatch(paused *bool, maxWriters, maxBuilding *int64) error
	PauseDispatchScope(runtime, account, reason, now string, resumeAt *string) error
	ResumeDispatchScope(runtime, account string) error
	QuotaPausePercent() (*int64, error)
	SetQuotaPausePercent(percent *int64) error
	ProviderQuota(runtime, account string) (*ProviderQuota, error)
	SaveProviderQuota(row ProviderQuota) error
}

// OperatorFilter contains validated, optional values; the backend owns all
// matching expressions and parameter binding, including literal text/PR search.
type OperatorFilter struct {
	Repository, Label, Status, Stage, Outcome, ClosedAfter, Query *string
	ClosedView                                                    string
	PendingTerminalPR, PendingReadyPR                             bool
	DeploymentCheck, DeploymentBranch                             *string
}
