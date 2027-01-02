package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"sort"
	"strings"
	"unicode"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func newWait(reason, trigger string) (*Wait, error) {
	space := func(r rune) bool { return unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f }
	if strings.TrimFunc(reason, space) == "" || strings.TrimFunc(trigger, space) == "" {
		return nil, errors.New("A wait requires both a reason and a resume trigger")
	}
	return &Wait{reason, trigger}, nil
}

var githubRemote = regexp.MustCompile(`(?i)^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([a-z0-9_.-]+/[a-z0-9_.-]+?)(?:\.git)?/?$`)

func githubRepository(remote string) *string {
	for _, r := range remote {
		if r > 127 {
			return nil
		}
	}
	match := githubRemote.FindStringSubmatch(remote)
	if match == nil {
		return nil
	}
	return &match[1]
}

// resolveRepository maps a GitHub owner/name, case-insensitively, to its one registered
// repository ID. Repository IDs cannot contain "/", so an exact ID always passes through.
func resolveRepository(tx storage.Tx, reference string) (string, error) {
	if !strings.Contains(reference, "/") {
		return reference, nil
	}
	repositories, err := tx.Repositories()
	if err != nil {
		return "", err
	}
	matches := []string{}
	for _, repository := range repositories {
		if name := githubRepository(repository.Remote); name != nil && strings.EqualFold(*name, reference) {
			matches = append(matches, repository.ID)
		}
	}
	sort.Strings(matches)
	switch len(matches) {
	case 0:
		return "", &Missing{fmt.Sprintf("Repository not registered: no registered repository has GitHub name %s", reference)}
	case 1:
		return matches[0], nil
	}
	return "", &Conflict{fmt.Sprintf("GitHub name %s matches several registered repositories (%s); pass one repository ID",
		reference, strings.Join(matches, ", "))}
}

func checkAttempt(tx storage.Tx, writerID, executionID string, state State, attemptID, stage string) error {
	current, err := tx.CurrentAttemptStage(writerID, executionID, attemptID)
	if err == storage.ErrNotFound || (err == nil && (stage != string(state.Stage) || current != string(state.Stage))) {
		return &Conflict{"Writer, attempt, or stage is no longer current"}
	}
	return err
}

// captainReply marks a question Phalanx raised itself. A Captain answers it or escalates it;
// only a question a writer asks waits on the owner.
const captainReply = "Captain reply"

// waitsOnCaptain also covers work that stopped after five failures before those waits named a Captain.
func waitsOnCaptain(trigger string) bool {
	return trigger == captainReply || trigger == "owner intervention"
}

func stalledRework(tx storage.Tx, executionID string, next State) (map[string]any, error) {
	const repeatLimit = 2
	text := func(value *string) string {
		if value == nil {
			return "None"
		}
		return *value
	}
	var prompt string
	var evidence string
	if next.Stage == ReportDrafting {
		repeated, err := tx.RepeatedReportRework(executionID, *next.ReportDraft, next.ReportReviewFindings, repeatLimit)
		if err != nil || !repeated {
			return nil, err
		}
		prompt = fmt.Sprintf("The same report draft and findings returned after %d revision rounds. Give direction, then reply to retry drafting.", repeatLimit)
		evidence = fmt.Sprintf("Report revision %s\n\nLatest findings:\n%s", *next.ReportDraft, text(next.ReportReviewFindings))
	} else {
		total, repeated, err := tx.ReworkCounts(executionID, *next.Findings)
		if err != nil {
			return nil, err
		}
		switch {
		case repeated >= repeatLimit:
			prompt = fmt.Sprintf("The same findings returned after %d revision rounds", repeatLimit)
		case total >= 10:
			prompt = "The PR needed 10 revision rounds without becoming ready"
		default:
			return nil, nil
		}
		prompt += ". Resolve the PR or give direction, then reply to retry."
		evidence = fmt.Sprintf("%s, candidate %s\n\nLatest findings:\n%s",
			text(next.PrimaryPR), text(next.Candidate), *next.Findings)
	}
	handoff := []rune(evidence)
	if len(handoff) > 16000 {
		handoff = handoff[:16000]
	}
	return map[string]any{
		"prompt":  prompt,
		"handoff": string(handoff),
	}, nil
}

func checkDeliveryDecision(tx storage.Tx, row storage.Execution, state State, outcome Outcome, head *string) error {
	if outcome == QuestionObsolete {
		raw, err := tx.InputWaitDetails(row.ID, row.Version)
		if err != nil {
			return err
		}
		var details struct {
			DecisionHead *string            `json:"decision_head"`
			Question     *contract.Question `json:"question"`
		}
		if err := json.Unmarshal([]byte(raw), &details); err != nil {
			return err
		}
		if details.Question == nil || !present(head) || !sameText(details.DecisionHead, head) {
			return &Conflict{"Only the active question for this exact decision head can be retired without a reply"}
		}
	} else if head != nil && !sameText(state.Candidate, head) {
		return &Conflict{"The decision head must match the current delivery candidate"}
	}
	return nil
}

func (a *App) result(tx storage.Tx, itemID, executionID, writerID string, request contract.WriterResult) (storage.Execution, error) {
	row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
	if err != nil {
		return storage.Execution{}, err
	}
	outcome := Outcome(request.Outcome)
	if request.AttemptID == nil {
		writer, err := boundWriter(tx, itemID, executionID, writerID)
		if err != nil {
			return storage.Execution{}, err
		}
		active, err := tx.OpenAttempt(executionID)
		if err != nil {
			return storage.Execution{}, err
		}
		question := state.Status == WaitingForExternal && outcome == NeedsInput && request.Question != nil
		obsolete := state.Status == WaitingForInput && outcome == QuestionObsolete && request.Wait != nil
		delivery := state.Stage == Delivery && (outcome == ExternalWait || question || obsolete)
		held := state.Stage != Delivery && outcome == ExternalWait &&
			(state.Status == Queued && request.Wait != nil || WorkHeld(state))
		if writer.EndedAt != nil || writer.AttemptID != nil || active != nil || !(delivery || held) ||
			request.Stage != string(state.Stage) || state.Stopping != nil || state.PendingOutput != nil {
			return storage.Execution{}, &Conflict{"An attempt-free result requires the bound writer without an open attempt, " +
				"and either a delivery control in its matching state or queued or held work before delivery"}
		}
		if delivery && state.PublicationMode != ReadyMode && request.DecisionHead != nil {
			return storage.Execution{}, &Conflict{"Exact-head decisions require ready delivery"}
		}
		if delivery {
			if err := checkDeliveryDecision(tx, row, state, outcome, request.DecisionHead); err != nil {
				return storage.Execution{}, err
			}
		}
	} else if err := checkAttempt(tx, writerID, executionID, state, *request.AttemptID, request.Stage); err != nil {
		return storage.Execution{}, err
	}
	if outcome == FlakyResolved {
		return a.resolveFlakyTest(tx, itemID, row, state, request)
	}
	if outcome == NoChange {
		return a.completeNoChange(tx, itemID, row, state, request)
	}
	reviewed := request.Candidate
	if outcome == Succeeded {
		reviewed = request.ReviewedCandidate
	}
	if request.ReviewNotes != nil && (state.Stage != SelfReview || state.Candidate == nil || !sameText(state.Candidate, reviewed)) {
		return storage.Execution{}, &Conflict{"Review notes require self-review evidence for the current candidate"}
	}
	var wait *Wait
	if request.Wait != nil {
		wait, err = newWait(request.Wait.Reason, request.Wait.Trigger)
		if err != nil {
			return storage.Execution{}, err
		}
	}
	if request.Question != nil {
		reason := request.Question.Prompt
		if wait != nil {
			reason = wait.Reason
		}
		wait, err = newWait(reason, "owner reply")
		if err != nil {
			return storage.Execution{}, err
		}
	}
	details := map[string]any{
		"attempt_id": request.AttemptID, "stage": request.Stage, "outcome": request.Outcome,
		"retry_after_seconds": request.RetryAfterSeconds, "wait": request.Wait, "question": nil,
		"failure_reason": request.FailureReason, "candidate": request.Candidate,
		"report_revision": request.ReportRevision, "report_review_notes": request.ReportReviewNotes,
		"reviewed_candidate": request.ReviewedCandidate,
	}
	if request.Question != nil {
		details["question"] = request.Question
	}
	if request.DecisionHead != nil {
		details["decision_head"] = request.DecisionHead
	}
	if request.ReviewNotes != nil {
		details["review_notes"] = request.ReviewNotes
	}
	if request.PRURL != nil {
		details["pr_url"] = request.PRURL
	}
	if request.AttemptID == nil {
		details["writer_id"] = writerID
	}
	publishing := state.Stage == Publication && outcome == Succeeded
	if (request.PRURL != nil) != publishing {
		return storage.Execution{}, &Conflict{"A successful publication result reports the PR URL, and only it does"}
	}
	var holdHead *string
	if wait != nil && (publishing || state.Stage == Delivery && outcome == ExternalWait) {
		holdHead, err = tx.Handoff(row.ID)
		if err != nil {
			return storage.Execution{}, err
		}
		if !present(holdHead) {
			holdHead = state.Candidate
		}
	}
	var published *string
	if publishing {
		item, err := tx.Item(itemID)
		if err != nil {
			return storage.Execution{}, err
		}
		repo, err := tx.Repository(item.RepositoryID)
		if err != nil {
			return storage.Execution{}, err
		}
		name := githubRepository(repo.Remote)
		if name == nil || !strings.HasPrefix(strings.ToLower(*request.PRURL), "https://github.com/"+strings.ToLower(*name)+"/pull/") {
			return storage.Execution{}, &Conflict{"The PR must be in the item's registered GitHub repository"}
		}
		text := "https://github.com/" + *name + "/pull/" + (*request.PRURL)[strings.LastIndexByte(*request.PRURL, '/')+1:]
		published = &text
		previous, err := tx.PreviousMergedPR(itemID, executionID, text)
		if err != nil {
			return storage.Execution{}, err
		}
		if previous {
			return storage.Execution{}, &Conflict{text + " was already merged for an earlier execution. Publish this execution's work in a new PR"}
		}
	}
	var retryAt *int64
	if request.RetryAfterSeconds != nil && request.FailureReason == nil {
		return storage.Execution{}, &Conflict{"A retry delay requires a technical failure reason"}
	}
	if request.FailureReason != nil {
		if outcome != FailureOutcome || wait != nil {
			return storage.Execution{}, &Conflict{"A technical failure reason requires a failed result without an explicit wait"}
		}
		if row.RetryCount >= 4 {
			attempts := "stopped worker attempts"
			if request.RetryAfterSeconds != nil {
				attempts = "technical failures"
			}
			wait, err = newWait("Five "+attempts+" require a recovery decision.\n\n"+*request.FailureReason, captainReply)
			if err != nil {
				return storage.Execution{}, err
			}
		} else {
			now := a.Clock().UnixMilli()
			at := now + (5<<row.RetryCount)*1000
			if request.RetryAfterSeconds != nil {
				delay, err := request.RetryAfterSeconds.Int64()
				if err != nil {
					return storage.Execution{}, err
				}
				at = max(at, now+delay*1000)
			}
			retryAt = &at
			details["retry_at_ms"] = at
		}
	}
	if request.ReportReviewNotes != nil && (state.Stage != ReportReview ||
		(outcome != Succeeded && outcome != ChangesRequired)) {
		return storage.Execution{}, &Conflict{"Review notes require a successful review or changes-required result"}
	}
	draft := request.ReportRevision
	if request.ReportMarkdown != nil {
		if state.Stage != ReportDrafting || outcome != Succeeded {
			return storage.Execution{}, &Conflict{"Markdown is accepted on a successful report drafting result"}
		}
		if draft != nil {
			return storage.Execution{}, &Conflict{"The server derives the revision from the draft Markdown"}
		}
		revision := contract.Digest(*request.ReportMarkdown)
		draft = &revision
		if err := tx.InsertDraft(executionID, revision, *request.ReportMarkdown); err != nil {
			return storage.Execution{}, err
		}
		details["report_revision"] = revision
	} else if state.Stage == ReportDrafting && outcome == Succeeded {
		return storage.Execution{}, &Conflict{"Successful drafting requires the draft Markdown"}
	}
	if state.Stage == ReportStorage && outcome == Succeeded {
		if draft == nil || !sameText(draft, state.ReportDraft) {
			return storage.Execution{}, &Conflict{"Storage requires the current reviewed draft revision"}
		}
		exists, err := tx.DraftExists(executionID, *draft)
		if err != nil {
			return storage.Execution{}, err
		}
		if !exists {
			return storage.Execution{}, &Conflict{"Reviewed draft Markdown is unavailable"}
		}
	}
	var findings *string
	if outcome == ChangesRequired {
		findings = request.ReviewNotes
	}
	view, err := a.apply(tx, itemID, row, state, Result, details, DecisionOptions{
		Outcome: outcome, Wait: wait, HoldHead: holdHead, RetryAllowed: retryAt != nil,
		Evidence: Evidence{Candidate: request.Candidate, ReviewedCandidate: request.ReviewedCandidate,
			ReportDraft: draft, ReviewedReport: draft, ReportReviewNotes: request.ReportReviewNotes,
			Findings: findings, PublishedPR: published},
	}, request.AttemptID, retryAt)
	if err != nil || outcome != ExternalWait || state.Stage == Delivery {
		return view, err
	}
	return view, releaseHeldBuilding(tx, view, &writerID)
}

var flakyFlagReference = regexp.MustCompile(`\bflaky_test_suspected_[0-9a-f]{24}\b`)

const noChangeCriterion = "Verified no-change is acceptable."

func (a *App) completeNoChange(tx storage.Tx, itemID string, row storage.Execution, state State, request contract.WriterResult) (storage.Execution, error) {
	item, err := tx.Item(itemID)
	if err != nil {
		return storage.Execution{}, err
	}
	var scope struct {
		AcceptanceCriteria []string `json:"acceptance_criteria"`
	}
	if err := json.Unmarshal([]byte(item.Request), &scope); err != nil {
		return storage.Execution{}, err
	}
	if !slices.Contains(scope.AcceptanceCriteria, noChangeCriterion) {
		return storage.Execution{}, &Conflict{"The item's acceptance criteria do not authorize verified no-change closure"}
	}
	published, err := tx.AttemptStageExists(row.ID, string(Publication))
	if err != nil {
		return storage.Execution{}, err
	}
	if published {
		return storage.Execution{}, &Conflict{"No-change closure cannot replace reconciliation of a prior publication attempt"}
	}
	evidence := request.NoChange
	markdown := fmt.Sprintf("# Verified no change\n\nInspected base: `%s`\n\n## Candidates considered\n\n%s\n\n## Checks run\n\n%s",
		evidence.BaseSHA, evidence.Candidates, evidence.Checks)
	if err := tx.InsertReport(row.ID, markdown); err != nil {
		return storage.Execution{}, err
	}
	output := &StoredReport{Reference: "/v1/items/" + itemID + "/executions/" + row.ID + "/report", VerifiedNoChange: true}
	return a.apply(tx, itemID, row, state, Result, map[string]any{
		"attempt_id": request.AttemptID, "stage": request.Stage, "outcome": request.Outcome, "no_change": evidence,
	}, DecisionOptions{Outcome: NoChange, Evidence: Evidence{StoredReport: output}}, request.AttemptID, nil)
}

func (a *App) resolveFlakyTest(tx storage.Tx, itemID string, row storage.Execution, state State, request contract.WriterResult) (storage.Execution, error) {
	item, err := tx.Item(itemID)
	if err != nil {
		return storage.Execution{}, err
	}
	var scope struct {
		Goal string `json:"goal"`
	}
	if err := json.Unmarshal([]byte(item.Request), &scope); err != nil {
		return storage.Execution{}, err
	}
	flag := *request.FlakyFlag
	linked := false
	for _, reference := range flakyFlagReference.FindAllString(scope.Goal, -1) {
		linked = linked || reference == flag
	}
	if !linked {
		return storage.Execution{}, &Conflict{"This quarantine item does not name the flaky-test flag"}
	}
	repo, err := tx.Repository(item.RepositoryID)
	if err != nil {
		return storage.Execution{}, err
	}
	name := githubRepository(repo.Remote)
	if name == nil || !regexp.MustCompile(`(?i)https://github\.com/`+regexp.QuoteMeta(*name)+`/actions/runs/[1-9][0-9]*\b`).
		MatchString(*request.ReportMarkdown) {
		return storage.Execution{}, &Conflict{"A flaky resolution requires Actions run evidence in the item's repository"}
	}
	flags, err := tx.StoredFlags("")
	if err != nil {
		return storage.Execution{}, err
	}
	for _, current := range flags {
		if current.Kind == flag && current.ItemID == "" && current.ExecutionID == "" && current.CaptainID == "" &&
			!strings.HasPrefix(current.Reason, item.RepositoryID+": test ") {
			return storage.Execution{}, &Conflict{"The flaky-test flag belongs to another repository"}
		}
	}
	markdown := fmt.Sprintf("# Flaky-test resolution: %s\n\nFlag: `%s`\n\n%s", *request.FlakyVerdict, flag, *request.ReportMarkdown)
	if err := tx.InsertReport(row.ID, markdown); err != nil {
		return storage.Execution{}, err
	}
	output := &StoredReport{Reference: "/v1/items/" + itemID + "/executions/" + row.ID + "/report", ResolvedFlakyFlag: &flag}
	view, err := a.apply(tx, itemID, row, state, Result, map[string]any{
		"attempt_id": request.AttemptID, "stage": request.Stage, "outcome": request.Outcome,
		"flaky_flag": flag, "flaky_verdict": request.FlakyVerdict,
	}, DecisionOptions{Outcome: FlakyResolved, Evidence: Evidence{StoredReport: output}}, request.AttemptID, nil)
	if err != nil {
		return storage.Execution{}, err
	}
	_, err = tx.ClearFlag(flag, "", "", "")
	return view, err
}

// releaseHeldBuilding frees Building from a held execution's writer; it keeps Total, and
// claimNext reacquires Building when the cleared hold requeues the stage.
func releaseHeldBuilding(tx storage.Tx, view storage.Execution, writerID *string) error {
	next, err := readState(view.State)
	if err != nil || !WorkHeld(next) {
		return err
	}
	if writerID == nil {
		writer, err := tx.OpenWriterRecord(view.ID)
		if err != nil || writer == nil {
			return err
		}
		writerID = &writer.ID
	}
	return tx.RelinquishBuilding(*writerID)
}

func (a *App) advanceWriter(tx storage.Tx, writerID string, previousAttempt *string, view storage.Execution) (any, error) {
	var snapshot *admissionContext
	writer, err := writerRecord(tx, writerID)
	if err != nil {
		return nil, err
	}
	if writer.EndedAt == nil {
		state, err := readState(view.State)
		if err != nil {
			return nil, err
		}
		if Terminal(state.Status) {
			if err := tx.EndWriters(writer.ExecutionID, executionEndReason(state.Status), timestamp(a.Clock())); err != nil {
				return nil, err
			}
		} else {
			var previous string
			if previousAttempt != nil {
				previous, err = tx.AttemptStage(*previousAttempt)
				if err != nil && err != storage.ErrNotFound {
					return nil, err
				}
			}
			if Stage(previous) == SelfReview && state.Stage == Publication {
				if err := tx.RelinquishBuilding(writerID); err != nil {
					return nil, err
				}
				if err := tx.SetHandoff(writer.ExecutionID, nil); err != nil {
					return nil, err
				}
				writer, err = writerRecord(tx, writerID)
				if err != nil {
					return nil, err
				}
			}
			snapshot, err = a.claimNext(tx, writer, previousAttempt, nil)
			if err != nil {
				return nil, err
			}
		}
	}
	writer, err = writerRecord(tx, writerID)
	if err != nil {
		return nil, err
	}
	return a.bindingWithContext(tx, writer, snapshot)
}

func (a *App) WriterResult(ctx context.Context, itemID, executionID, writerID string, request contract.WriterResult, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "result:"+itemID+":"+executionID, key,
			map[string]any{"body": request, "writer_id": writerID}, func() (any, error) {
				view, err := a.result(tx, itemID, executionID, writerID, request)
				if err != nil {
					return nil, err
				}
				return a.advanceWriter(tx, writerID, request.AttemptID, view)
			})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}

func (a *App) WriterStopConfirmed(ctx context.Context, itemID, executionID, writerID string, request contract.AttemptEvent, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "stop_confirmed:"+itemID+":"+executionID, key,
			map[string]any{"body": request, "writer_id": writerID}, func() (any, error) {
				row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
				if err != nil {
					return nil, err
				}
				var attemptID *string
				if request.AttemptID != "" {
					attemptID = &request.AttemptID
					if err := checkAttempt(tx, writerID, executionID, state, *attemptID, request.Stage); err != nil {
						return nil, err
					}
				} else {
					writer, err := boundWriter(tx, itemID, executionID, writerID)
					if err != nil {
						return nil, err
					}
					active, err := tx.OpenAttempt(executionID)
					if err != nil {
						return nil, err
					}
					if writer.EndedAt != nil || writer.AttemptID != nil || active != nil || request.Stage != string(state.Stage) {
						return nil, &Conflict{"Attempt-free stop confirmation requires the current writer, stage, and no open attempt"}
					}
				}
				if err := a.confirmStopped(tx, row, state, attemptID, map[string]any{"writer_id": writerID}); err != nil {
					return nil, err
				}
				view, err := tx.Execution(itemID, executionID)
				if err != nil {
					return nil, err
				}
				return a.advanceWriter(tx, writerID, attemptID, view)
			})
		return err
	})
	if err != nil {
		return nil, err
	}
	return a.finishResponse(ctx, result)
}
