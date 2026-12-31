package application

import (
	"encoding/json"
	"errors"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
)

type Stage string
type Status string

func executionEndReason(status Status) string { return "closed as " + string(status) }

type Target string
type PublicationMode string
type Event string
type Outcome string

const (
	Development    Stage = "development"
	SelfReview     Stage = "self_review"
	ReportDrafting Stage = "report_drafting"
	ReportReview   Stage = "report_review"
	ReportStorage  Stage = "report_storage"
	Publication    Stage = "publication"
	Delivery       Stage = "delivery"

	Queued             Status = "queued"
	Running            Status = "running"
	WaitingForInput    Status = "waiting_for_input"
	WaitingForExternal Status = "waiting_for_external"
	Completed          Status = "completed"
	Failed             Status = "failed"
	Cancelled          Status = "cancelled"

	ReportTarget Target = "report"
	ReadyTarget  Target = "ready_for_check_in"
	MergedTarget Target = "checked_in"

	ReadyMode PublicationMode = "ready"
	DraftMode PublicationMode = "draft"

	Claim         Event = "claim"
	Result        Event = "result"
	ReplyEvent    Event = "reply"
	Retry         Event = "retry"
	Exhausted     Event = "exhausted"
	Cancel        Event = "cancel"
	CloseFailure  Event = "close_failure"
	StopConfirmed Event = "stop_confirmed"
	PRObserved    Event = "pr_observed"
	ReadyRevoked  Event = "ready_revoked"
	// ExternalDelivery records a checked_in target met by a verified merge made outside a Phalanx writer.
	ExternalDelivery Event = "external_delivery"
	Finalize         Event = "finalize"
	Hold             Event = "hold"

	Succeeded        Outcome = "succeeded"
	ChangesRequired  Outcome = "changes_required"
	NeedsInput       Outcome = "needs_input"
	FailureOutcome   Outcome = "failed"
	ExternalWait     Outcome = "external_wait"
	QuestionObsolete Outcome = "question_obsolete"
	FlakyResolved    Outcome = "flaky_resolved"
	NoChange         Outcome = "no_change"
)

func Terminal(status Status) bool {
	return status == Completed || status == Failed || status == Cancelled
}

type Revision struct {
	Head string `json:"head"`
	Base string `json:"base"`
}

type PullRequest struct {
	URL         string   `json:"url"`
	Revision    Revision `json:"revision"`
	Draft       bool     `json:"draft"`
	MergeCommit *string  `json:"merge_commit"`
	Closed      bool     `json:"closed"`
	MergeMethod *string  `json:"merge_method"`
	MergedAt    *string  `json:"merged_at"`
}

type StoredReport struct {
	Reference         string  `json:"reference"`
	DraftRevision     *string `json:"draft_revision"`
	ResolvedFlakyFlag *string `json:"resolved_flaky_flag,omitempty"`
	VerifiedNoChange  bool    `json:"verified_no_change,omitempty"`
}

type FinalOutput struct {
	PR     *PullRequest
	Report *StoredReport
}

func (output FinalOutput) MarshalJSON() ([]byte, error) {
	value, err := output.JSONValue()
	if err != nil {
		return nil, err
	}
	return json.Marshal(value)
}

func (output FinalOutput) JSONValue() (any, error) {
	if (output.PR == nil) == (output.Report == nil) {
		return nil, errors.New("Exactly one final output variant is required")
	}
	if output.PR != nil {
		return output.PR, nil
	}
	return output.Report, nil
}

func (output *FinalOutput) UnmarshalJSON(data []byte) error {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		return err
	}
	*output = FinalOutput{}
	if _, ok := fields["reference"]; ok {
		output.Report = &StoredReport{}
		return json.Unmarshal(data, output.Report)
	}
	output.PR = &PullRequest{}
	return json.Unmarshal(data, output.PR)
}

type Wait struct {
	Reason  string `json:"reason"`
	Trigger string `json:"trigger"`
}

type State struct {
	Target               Target          `json:"target"`
	Stage                Stage           `json:"stage"`
	Status               Status          `json:"status"`
	Candidate            *string         `json:"candidate"`
	PrimaryPR            *string         `json:"primary_pr"`
	ReportDraft          *string         `json:"report_draft"`
	Wait                 *Wait           `json:"wait"`
	ExternalHold         *Wait           `json:"external_hold,omitempty"`
	ExternalHoldHead     *string         `json:"external_hold_head,omitempty"`
	RepairRetired        bool            `json:"repair_retired,omitempty"`
	Stopping             *Status         `json:"stopping"`
	PendingOutput        *Status         `json:"pending_output"`
	ReadyRevision        *Revision       `json:"ready_revision"`
	FinalOutput          *FinalOutput    `json:"final_output"`
	ReportReviewFindings *string         `json:"report_review_findings"`
	Findings             *string         `json:"findings"`
	PublicationMode      PublicationMode `json:"publication_mode"`
	Soak                 *Soak           `json:"quarantine_soak,omitempty"`
}

func Start(target Target, mode PublicationMode) State {
	stage := Development
	if target == ReportTarget {
		stage = ReportDrafting
	}
	return State{Target: target, Stage: stage, Status: Queued, PublicationMode: mode}
}

type Evidence struct {
	Candidate          *string       `json:"candidate"`
	PR                 *PullRequest  `json:"pr"`
	ReviewedCandidate  *string       `json:"reviewed_candidate"`
	ReportDraft        *string       `json:"report_draft"`
	ReviewedReport     *string       `json:"reviewed_report"`
	StoredReport       *StoredReport `json:"stored_report"`
	ReportReviewNotes  *string       `json:"report_review_notes"`
	Findings           *string       `json:"findings"`
	PRReady            bool          `json:"pr_ready"`
	OffBase            bool          `json:"off_base"`
	PublishedPR        *string       `json:"published_pr"`
	MergedHeadAncestor *string       `json:"merged_head_ancestor"`
}

type DecisionOptions struct {
	SoakObservation *contract.SoakObservation
	ObservedAt      time.Time
	Outcome         Outcome  `json:"outcome"`
	Evidence        Evidence `json:"evidence"`
	Wait            *Wait    `json:"wait"`
	HoldHead        *string  `json:"hold_head,omitempty"`
	RetryAllowed    bool     `json:"retry_allowed"`
}

func present(value *string) bool { return value != nil && *value != "" }

func sameText(a, b *string) bool {
	return a != nil && b != nil && *a == *b
}

func queue(state State, stage Stage) State {
	if stage != "" {
		state.Stage = stage
	}
	state.Status, state.Wait = Queued, nil
	return state
}

func waiting(state State, status Status, wait *Wait) (State, error) {
	if wait == nil {
		return State{}, &Conflict{"Waiting requires a reason and resume trigger"}
	}
	state.Status, state.Wait = status, wait
	return state, nil
}

func closeState(state State, status Status, output FinalOutput) (State, error) {
	if !Terminal(status) {
		return State{}, &Conflict{"Closure requires a terminal status"}
	}
	if status != Completed || state.Target == ReportTarget ||
		output.Report != nil && (output.Report.ResolvedFlakyFlag != nil || output.Report.VerifiedNoChange) {
		if output.Report == nil || strings.TrimSpace(output.Report.Reference) == "" {
			return State{}, &Conflict{"Closure requires a stored Markdown report"}
		}
	} else if output.PR == nil {
		return State{}, &Conflict{"Closure requires a verified PR"}
	}
	state.Status, state.FinalOutput = status, &output
	state.Wait, state.Stopping, state.PendingOutput = nil, nil, nil
	state.ExternalHold, state.ExternalHoldHead = nil, nil
	return state, nil
}

func finalizeReport(state State, status Status, report *StoredReport) (State, error) {
	if report != nil {
		return closeState(state, status, FinalOutput{Report: report})
	}
	state.Stopping, state.PendingOutput = nil, &status
	return waiting(state, WaitingForExternal, &Wait{"Store the final Markdown report", "retry finalization"})
}

func deliveryWait(state State) *Wait {
	if state.ExternalHold != nil {
		return state.ExternalHold
	}
	if state.PublicationMode == DraftMode {
		return &Wait{"Verify the primary PR is an open draft at the reviewed candidate and target base", "reconciler observation"}
	}
	return &Wait{"GitHub checks, reviews and merge of the primary PR", "reconciler observation"}
}

// WorkHeld reports an owner-directed hold recorded before delivery. It parks the execution
// outside pickup and active-overdue accounting until the hold is cleared.
func WorkHeld(state State) bool {
	return state.Stage != Delivery && state.Status == WaitingForExternal && state.ExternalHold != nil && state.Stopping == nil
}

// holdWork records, replaces or clears (nil wait) a work hold before delivery.
func holdWork(state State, wait *Wait) (State, error) {
	if wait == nil {
		if !WorkHeld(state) {
			return State{}, &Conflict{"No work hold is active"}
		}
		state.ExternalHold = nil
		return queue(state, ""), nil
	}
	if state.Status != Queued && state.Status != Running && !WorkHeld(state) {
		return State{}, &Conflict{"A work hold requires queued work, an open attempt or an active work hold"}
	}
	state.ExternalHold = wait
	return waiting(state, WaitingForExternal, wait)
}

func prObserved(state State, evidence Evidence) (State, error) {
	pr := evidence.PR
	if state.Stage != Delivery || state.Target == ReportTarget || pr == nil || pr.URL == "" ||
		pr.Revision.Head == "" || pr.Revision.Base == "" || state.PrimaryPR == nil || *state.PrimaryPR != pr.URL {
		return State{}, &Conflict{"A PR observation requires the PR this execution's writer published, in delivery"}
	}
	if state.Status == Completed {
		var output *PullRequest
		if state.FinalOutput != nil {
			output = state.FinalOutput.PR
		}
		if state.Target != ReadyTarget || output == nil || output.Draft || present(output.MergeCommit) ||
			state.ReadyRevision == nil || !pr.Closed || pr.Draft || !present(pr.MergeCommit) ||
			!present(pr.MergedAt) || evidence.OffBase ||
			(pr.Revision.Head != output.Revision.Head &&
				(evidence.MergedHeadAncestor == nil || *evidence.MergedHeadAncestor != output.Revision.Head)) {
			return state, nil
		}
		state.Candidate, state.ReadyRevision, state.FinalOutput = &pr.Revision.Head, &pr.Revision, &FinalOutput{PR: pr}
		return state, nil
	}
	if present(pr.MergeCommit) && evidence.OffBase {
		state.ReadyRevision = nil
		return waiting(state, WaitingForInput,
			&Wait{pr.URL + " was merged into a branch other than the item's target", "owner reply"})
	}
	if present(pr.MergeCommit) {
		if pr.Draft {
			return State{}, &Conflict{"A verified merge cannot be a draft"}
		}
		state.Candidate, state.ReadyRevision = &pr.Revision.Head, &pr.Revision
		return closeState(state, Completed, FinalOutput{PR: pr})
	}
	if state.Status != WaitingForExternal {
		return state, nil
	}
	if state.PublicationMode == DraftMode && !pr.Closed {
		if state.Candidate == nil || pr.Revision.Head != *state.Candidate {
			state.Candidate, state.ReadyRevision = &pr.Revision.Head, nil
			return queue(state, SelfReview), nil
		}
		state.ReadyRevision = nil
		if pr.Draft && !evidence.OffBase {
			return closeState(state, Completed, FinalOutput{PR: pr})
		}
		return state, nil
	}
	if state.PublicationMode != DraftMode {
		state.Candidate = &pr.Revision.Head
	}
	if pr.Closed {
		state.ReadyRevision = nil
		return waiting(state, WaitingForInput, &Wait{pr.URL + " was closed without merging", "owner reply"})
	}
	if !evidence.PRReady || evidence.OffBase || state.ExternalHold != nil {
		state.ReadyRevision = nil
		return state, nil
	}
	state.ReadyRevision = &pr.Revision
	if state.Target == ReadyTarget {
		return closeState(state, Completed, FinalOutput{PR: pr})
	}
	return state, nil
}

// externalDelivery completes a checked_in execution whose work was merged outside a Phalanx
// writer. It also repairs a cancellation recorded for work whose merge is verified.
func externalDelivery(state State, evidence Evidence) (State, error) {
	pr := evidence.PR
	if state.Target != MergedTarget {
		return State{}, &Conflict{"External delivery only records a checked_in target"}
	}
	if pr == nil || pr.URL == "" || pr.Revision.Head == "" || pr.Revision.Base == "" || !pr.Closed || pr.Draft ||
		!present(pr.MergeCommit) || !present(pr.MergedAt) || evidence.OffBase {
		return State{}, &Conflict{"External delivery requires a verified merge into the item's target branch"}
	}
	switch {
	case state.Status == Completed || state.Status == Failed:
		return State{}, &Conflict{"Only open or cancelled executions can record external delivery"}
	case state.Status == Running:
		return State{}, &Conflict{"External delivery cannot complete work with an open attempt"}
	case state.Status != Cancelled && (state.Stopping != nil || state.PendingOutput != nil):
		return State{}, &Conflict{"Reconcile outstanding effects before recording external delivery"}
	case present(state.PrimaryPR) && *state.PrimaryPR != pr.URL:
		return State{}, &Conflict{"External delivery must describe the execution's primary PR"}
	}
	url := pr.URL
	state.Stage, state.PrimaryPR, state.Candidate, state.ReadyRevision = Delivery, &url, &pr.Revision.Head, &pr.Revision
	return closeState(state, Completed, FinalOutput{PR: pr})
}

func successful(state State, options DecisionOptions) (State, error) {
	evidence, wait := options.Evidence, options.Wait
	switch state.Stage {
	case Development:
		if !present(evidence.Candidate) {
			return State{}, &Conflict{"Development requires a recoverable candidate"}
		}
		state.Candidate, state.Findings = evidence.Candidate, nil
		return queue(state, SelfReview), nil
	case Publication:
		if !present(evidence.PublishedPR) {
			return State{}, &Conflict{"Publication requires the published PR's URL"}
		}
		state.Stage, state.PrimaryPR = Delivery, evidence.PublishedPR
		if wait != nil {
			if state.PublicationMode != ReadyMode {
				return State{}, &Conflict{"An initial release hold requires ready publication"}
			}
			state.ExternalHold, state.ExternalHoldHead = wait, options.HoldHead
		}
		return waiting(state, WaitingForExternal, deliveryWait(state))
	case Delivery:
		return waiting(state, WaitingForExternal, deliveryWait(state))
	case SelfReview:
		if !present(state.Candidate) || !sameText(state.Candidate, evidence.ReviewedCandidate) {
			return State{}, &Conflict{"Self-review evidence must match the candidate"}
		}
		return queue(state, Publication), nil
	case ReportDrafting:
		if !present(evidence.ReportDraft) {
			return State{}, &Conflict{"Drafting requires a recoverable report"}
		}
		state.ReportDraft, state.ReportReviewFindings = evidence.ReportDraft, nil
		return queue(state, ReportReview), nil
	case ReportReview:
		if !present(state.ReportDraft) || !sameText(state.ReportDraft, evidence.ReviewedReport) {
			return State{}, &Conflict{"Review must verify the current report draft"}
		}
		return queue(state, ReportStorage), nil
	case ReportStorage:
		if evidence.StoredReport == nil {
			if !present(state.ReportDraft) || !sameText(state.ReportDraft, evidence.ReportDraft) {
				return State{}, &Conflict{"Storage requires the current reviewed report draft"}
			}
			return finalizeReport(state, Completed, nil)
		}
		if !present(state.ReportDraft) || !sameText(state.ReportDraft, evidence.StoredReport.DraftRevision) {
			return State{}, &Conflict{"Storage must persist the reviewed report draft"}
		}
		return closeState(state, Completed, FinalOutput{Report: evidence.StoredReport})
	default:
		return State{}, &Conflict{"Unsupported successful stage result"}
	}
}

func changes(state State, evidence Evidence) (State, error) {
	switch state.Stage {
	case Publication, Delivery:
		return State{}, &Conflict{"Push fixes to the open PR; publication and delivery take no changes_required"}
	case ReportReview:
		if !present(state.ReportDraft) || !sameText(state.ReportDraft, evidence.ReportDraft) {
			return State{}, &Conflict{"Findings must match the report draft"}
		}
		state.ReportReviewFindings = evidence.ReportReviewNotes
		return queue(state, ReportDrafting), nil
	case SelfReview:
		if !present(state.Candidate) || !sameText(state.Candidate, evidence.Candidate) {
			return State{}, &Conflict{"Findings must match the candidate"}
		}
		state.Findings = evidence.Findings
		return queue(state, Development), nil
	default:
		return State{}, &Conflict{"Changes-required requires a self-review or report review"}
	}
}

func Decide(state State, event Event, options DecisionOptions) (State, error) {
	if event == SoakObserved && options.SoakObservation != nil {
		return observeSoak(state, *options.SoakObservation, options.ObservedAt)
	}
	evidence := options.Evidence
	if state.Status == Completed && event == PRObserved {
		return prObserved(state, evidence)
	}
	if event == ExternalDelivery {
		return externalDelivery(state, evidence)
	}
	if Terminal(state.Status) {
		return State{}, &Conflict{"A closed execution must be rerun as a new execution"}
	}
	if state.PendingOutput != nil {
		if event != Finalize {
			return State{}, &Conflict{"Only finalization may resume this execution"}
		}
		if evidence.StoredReport == nil && options.Wait != nil {
			state.Wait = options.Wait
			return state, nil
		}
		if *state.PendingOutput == Completed && evidence.StoredReport != nil &&
			(state.Stage != ReportStorage || !sameText(state.ReportDraft, evidence.StoredReport.DraftRevision)) {
			return State{}, &Conflict{"Finalization requires the reviewed report revision"}
		}
		return finalizeReport(state, *state.PendingOutput, evidence.StoredReport)
	}
	if state.Stopping != nil {
		if event == PRObserved && evidence.PR != nil && present(evidence.PR.MergeCommit) && !evidence.OffBase {
			return prObserved(state, evidence)
		}
		if event != StopConfirmed {
			return State{}, &Conflict{"Reconcile outstanding effects before closing"}
		}
		return finalizeReport(state, *state.Stopping, evidence.StoredReport)
	}
	if event == PRObserved {
		return prObserved(state, evidence)
	}
	if event == Cancel || event == CloseFailure {
		status := Cancelled
		if event == CloseFailure {
			status = Failed
		}
		if state.Status == Running || state.Status == WaitingForExternal || state.Stage == Delivery {
			state.Stopping = &status
			return waiting(state, WaitingForExternal,
				&Wait{"Reconcile outstanding effects, then run `phx work stop-confirmed --no-outstanding-effects` in the writer session. If unavailable, verify the session is stopped and withdraw it with `phx shift withdraw --stopped`.", "stop confirmed"})
		}
		return finalizeReport(state, status, evidence.StoredReport)
	}
	switch event {
	case ReadyRevoked:
		if state.Stage != Delivery {
			return State{}, &Conflict{"Only delivery can revoke PR readiness"}
		}
		state.ReadyRevision = nil
		return state, nil
	case Claim:
		if state.Status != Queued {
			return State{}, &Conflict{"Only queued work can be claimed"}
		}
		state.Status = Running
		return state, nil
	case ReplyEvent:
		if state.Status != WaitingForInput {
			return State{}, &Conflict{"No input wait is active"}
		}
		return queue(state, ""), nil
	case Retry:
		if state.Status != Running && state.Status != WaitingForInput {
			return State{}, &Conflict{"Retry requires an active attempt or input wait"}
		}
		if options.RetryAllowed {
			return queue(state, ""), nil
		}
		return waiting(state, WaitingForInput, options.Wait)
	case Exhausted:
		if state.Status != Running {
			return State{}, &Conflict{"Provider exhaustion requeues only an active attempt"}
		}
		return queue(state, ""), nil
	}
	if event == Result && state.Stage == Delivery {
		if state.Status == WaitingForExternal && options.Outcome == NeedsInput {
			return waiting(state, WaitingForInput, options.Wait)
		}
		if options.Outcome == ExternalWait {
			if state.PublicationMode != ReadyMode {
				return State{}, &Conflict{"External holds require ready delivery"}
			}
			if state.Status != WaitingForExternal && !(state.Status == Running && options.Wait != nil) {
				return State{}, &Conflict{"Record a delivery hold while running or waiting for GitHub; clear it while waiting for GitHub. Read work status before retrying"}
			}
			state.ReadyRevision = nil
			state.ExternalHold, state.ExternalHoldHead = options.Wait, options.HoldHead
			return waiting(state, WaitingForExternal, deliveryWait(state))
		}
		if state.Status == WaitingForInput && options.Outcome == QuestionObsolete {
			state.ReadyRevision = nil
			return queue(state, Delivery), nil
		}
	}
	if event == Hold || event == Result && options.Outcome == ExternalWait {
		if state.Stage == Delivery {
			return State{}, &Conflict{"Delivery holds use the bound writer's work wait command"}
		}
		return holdWork(state, options.Wait)
	}
	if event != Result || state.Status != Running {
		return State{}, &Conflict{"Stage results require a running attempt"}
	}
	switch options.Outcome {
	case Succeeded:
		return successful(state, options)
	case FlakyResolved:
		if state.Stage != Development || state.Target == ReportTarget || state.PrimaryPR != nil ||
			evidence.StoredReport == nil || evidence.StoredReport.ResolvedFlakyFlag == nil {
			return State{}, &Conflict{"A flaky resolution requires unpublished quarantine development and a stored evidence report"}
		}
		return closeState(state, Completed, FinalOutput{Report: evidence.StoredReport})
	case NoChange:
		if state.Stage != Development || state.Target == ReportTarget || state.PrimaryPR != nil ||
			evidence.StoredReport == nil || !evidence.StoredReport.VerifiedNoChange {
			return State{}, &Conflict{"No-change closure requires unpublished development and a stored evidence report"}
		}
		state.Candidate, state.Findings = nil, nil
		return closeState(state, Completed, FinalOutput{Report: evidence.StoredReport})
	case ChangesRequired:
		return changes(state, evidence)
	case FailureOutcome:
		if options.RetryAllowed {
			return queue(state, ""), nil
		}
		return waiting(state, WaitingForInput, options.Wait)
	case NeedsInput:
		return waiting(state, WaitingForInput, options.Wait)
	default:
		return State{}, &Conflict{"Missing stage outcome"}
	}
}
