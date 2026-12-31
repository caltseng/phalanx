package contract

import (
	"encoding/json"
	"math/big"
)

const PullURLPattern = `^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]{0,9}$`

var stages = []string{"development", "self_review", "report_drafting", "report_review", "report_storage", "publication", "delivery"}

type WaitInput struct {
	Reason  string `json:"reason"`
	Trigger string `json:"trigger"`
}

type Question struct {
	Prompt          string   `json:"prompt"`
	Options         []string `json:"options"`
	ProposedDefault *string  `json:"proposed_default"`
	Handoff         string   `json:"handoff"`
}

type WriterResult struct {
	ExpectedVersion   json.Number       `json:"expected_version"`
	AttemptID         *string           `json:"attempt_id"`
	Stage             string            `json:"stage"`
	Outcome           string            `json:"outcome"`
	RetryAfterSeconds *json.Number      `json:"retry_after_seconds"`
	Wait              *WaitInput        `json:"wait"`
	Question          *Question         `json:"question"`
	DecisionHead      *string           `json:"decision_head,omitempty"`
	FailureReason     *string           `json:"failure_reason"`
	Candidate         *string           `json:"candidate"`
	ReportMarkdown    *string           `json:"report_markdown"`
	ReportRevision    *string           `json:"report_revision"`
	ReportReviewNotes *string           `json:"report_review_notes"`
	ReviewedCandidate *string           `json:"reviewed_candidate"`
	ReviewNotes       *string           `json:"review_notes"`
	PRURL             *string           `json:"pr_url"`
	FlakyFlag         *string           `json:"flaky_flag,omitempty"`
	FlakyVerdict      *string           `json:"flaky_verdict,omitempty"`
	NoChange          *NoChangeEvidence `json:"no_change,omitempty"`
}

type NoChangeEvidence struct {
	BaseSHA    string `json:"base_sha"`
	Candidates string `json:"candidates"`
	Checks     string `json:"checks"`
}

// ExhaustionSignals are the provider-emitted codes that prove quota or rate-limit
// exhaustion. See docs/work-items.md for the source field for each signal.
var ExhaustionSignals = []string{
	"codex_error_info:usageLimitExceeded",
	"session_error_type:quota",
	"session_error_type:rate_limit",
	"claude_code_error:rate_limit",
}

// Exhaustion is a Captain's report that a stopped writer's provider refused
// work for quota or rate limits. ResumeAt is the provider's reset time, when known.
type Exhaustion struct {
	Signal   string     `json:"signal"`
	Evidence string     `json:"evidence"`
	ResumeAt *Timestamp `json:"resume_at"`
}

func (v *validator) exhaustion(value any, prefix []any) *Exhaustion {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(prefix)...)
		return nil
	}
	result := &Exhaustion{}
	if x, ok := v.required(body, "signal", prefix); ok {
		result.Signal = v.choice(x, location(prefix, "signal"), ExhaustionSignals)
	}
	if x, ok := v.required(body, "evidence", prefix); ok {
		result.Evidence = v.text(x, location(prefix, "evidence"), true, 1, 4000, nil)
	}
	if x, ok := body["resume_at"]; ok && x != nil {
		at := v.timestamp(x, location(prefix, "resume_at"))
		result.ResumeAt = &at
	}
	v.extras(ObjectKeys(value), []string{"signal", "evidence", "resume_at"}, prefix)
	return result
}

type AttemptEvent struct {
	ExpectedVersion json.Number `json:"expected_version"`
	AttemptID       string      `json:"attempt_id"`
	Stage           string      `json:"stage"`
}

// WorkHold is a Captain's owner-directed hold, or its clearing (nil Wait), on attempt-free work before delivery.
type WorkHold struct {
	CaptainID       string      `json:"captain_id"`
	ExpectedVersion json.Number `json:"expected_version"`
	Wait            *WaitInput  `json:"wait"`
}

func ValidateWorkHold(value any, keys []string) (WorkHold, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WorkHold{}, modelIssue(prefix)
	}
	v, result := validator{}, WorkHold{}
	if x, exists := v.required(body, "captain_id", prefix); exists {
		result.CaptainID = v.text(x, location(prefix, "captain_id"), false, 0, 0, identifier)
	}
	if x, exists := v.required(body, "expected_version", prefix); exists {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, exists := v.required(body, "wait", prefix); exists && x != nil {
		result.Wait = v.waitInput(x, location(prefix, "wait"))
	}
	v.extras(keys, []string{"captain_id", "expected_version", "wait"}, prefix)
	return result, v.issues
}

func (v *validator) optionalText(body map[string]any, name string, prefix []any) *string {
	if value, exists := body[name]; exists && value != nil {
		text := v.text(value, location(prefix, name), true, 1, 16000, nil)
		return &text
	}
	return nil
}

func (v *validator) waitInput(value any, prefix []any) *WaitInput {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(prefix)...)
		return nil
	}
	result := &WaitInput{}
	if x, ok := v.required(body, "reason", prefix); ok {
		result.Reason = v.text(x, location(prefix, "reason"), true, 1, 16000, nil)
	}
	if x, ok := v.required(body, "trigger", prefix); ok {
		result.Trigger = v.text(x, location(prefix, "trigger"), true, 1, 16000, nil)
	}
	v.extras(ObjectKeys(value), []string{"reason", "trigger"}, prefix)
	return result
}

func (v *validator) question(value any, prefix []any) *Question {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(prefix)...)
		return nil
	}
	result := &Question{Options: []string{}}
	if x, ok := v.required(body, "prompt", prefix); ok {
		result.Prompt = v.text(x, location(prefix, "prompt"), true, 1, 16000, nil)
	}
	if x, ok := body["options"]; ok {
		result.Options = v.texts(x, location(prefix, "options"), 20)
	}
	result.ProposedDefault = v.optionalText(body, "proposed_default", prefix)
	if x, ok := v.required(body, "handoff", prefix); ok {
		result.Handoff = v.text(x, location(prefix, "handoff"), true, 1, 16000, nil)
	}
	v.extras(ObjectKeys(value), []string{"prompt", "options", "proposed_default", "handoff"}, prefix)
	return result
}

func ValidateWriterResult(value any, keys []string) (WriterResult, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return WriterResult{}, modelIssue(prefix)
	}
	v, result := validator{}, WriterResult{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, ok := body["attempt_id"]; ok && x != nil {
		text := v.text(x, location(prefix, "attempt_id"), false, 0, 0, identifier)
		result.AttemptID = &text
	}
	if x, ok := v.required(body, "stage", prefix); ok {
		result.Stage = v.choice(x, location(prefix, "stage"), stages)
	}
	if x, ok := v.required(body, "outcome", prefix); ok {
		result.Outcome = v.choice(x, location(prefix, "outcome"), []string{"succeeded", "changes_required", "needs_input", "failed", "external_wait", "question_obsolete", "flaky_resolved", "no_change"})
	}
	if x, ok := body["retry_after_seconds"]; ok && x != nil {
		at := location(prefix, "retry_after_seconds")
		number := v.strictInteger(x, at, 0)
		integer, _ := new(big.Int).SetString(string(number), 10)
		if integer.Cmp(big.NewInt(1000000000000)) > 0 {
			v.issue("Input should be less than or equal to 1000000000000", at)
		}
		result.RetryAfterSeconds = &number
	}
	if x, ok := body["wait"]; ok && x != nil {
		result.Wait = v.waitInput(x, location(prefix, "wait"))
	}
	if x, ok := body["question"]; ok && x != nil {
		result.Question = v.question(x, location(prefix, "question"))
	}
	if x, ok := body["decision_head"]; ok && x != nil {
		text := v.text(x, location(prefix, "decision_head"), false, 0, 0, sha)
		result.DecisionHead = &text
	}
	result.FailureReason = v.optionalText(body, "failure_reason", prefix)
	result.Candidate = v.optionalText(body, "candidate", prefix)
	if x, ok := body["report_markdown"]; ok && x != nil {
		text := v.text(x, location(prefix, "report_markdown"), false, 1, 256000, nonspace)
		result.ReportMarkdown = &text
	}
	if x, ok := body["report_revision"]; ok && x != nil {
		text := v.text(x, location(prefix, "report_revision"), false, 0, 0, revision)
		result.ReportRevision = &text
	}
	result.ReportReviewNotes = v.optionalText(body, "report_review_notes", prefix)
	result.ReviewedCandidate = v.optionalText(body, "reviewed_candidate", prefix)
	result.ReviewNotes = v.optionalText(body, "review_notes", prefix)
	if x, ok := body["pr_url"]; ok && x != nil {
		text := v.text(x, location(prefix, "pr_url"), false, 0, 0, pullURL)
		result.PRURL = &text
	}
	result.FlakyFlag = v.optionalText(body, "flaky_flag", prefix)
	if x, ok := body["flaky_verdict"]; ok && x != nil {
		text := v.choice(x, location(prefix, "flaky_verdict"), []string{"not_flaky", "already_fixed"})
		result.FlakyVerdict = &text
	}
	if x, ok := body["no_change"]; ok && x != nil {
		at := location(prefix, "no_change")
		if evidence, ok := object(x); ok {
			result.NoChange = &NoChangeEvidence{}
			if value, ok := v.required(evidence, "base_sha", at); ok {
				result.NoChange.BaseSHA = v.text(value, location(at, "base_sha"), false, 0, 0, sha)
			}
			for field, destination := range map[string]*string{"candidates": &result.NoChange.Candidates, "checks": &result.NoChange.Checks} {
				if value, ok := v.required(evidence, field, at); ok {
					*destination = v.text(value, location(at, field), false, 1, 8000, nonspace)
				}
			}
			v.extras(ObjectKeys(x), []string{"base_sha", "candidates", "checks"}, at)
		} else {
			v.issue("Expected an evidence object", at)
		}
	}
	v.extras(keys, []string{"expected_version", "attempt_id", "stage", "outcome", "retry_after_seconds", "wait", "question",
		"decision_head", "failure_reason", "candidate", "report_markdown", "report_revision", "report_review_notes", "reviewed_candidate", "review_notes", "pr_url",
		"flaky_flag", "flaky_verdict", "no_change"}, prefix)
	if len(v.issues) == 0 {
		if result.Outcome == "no_change" {
			if result.Stage != "development" || result.AttemptID == nil || result.NoChange == nil ||
				result.Wait != nil || result.Question != nil || result.PRURL != nil || result.Candidate != nil ||
				result.ReviewedCandidate != nil || result.ReviewNotes != nil || result.ReportRevision != nil ||
				result.ReportMarkdown != nil || result.ReportReviewNotes != nil || result.FailureReason != nil ||
				result.RetryAfterSeconds != nil || result.DecisionHead != nil || result.FlakyFlag != nil ||
				result.FlakyVerdict != nil {
				v.issue("No-change closure requires a development attempt and no-change evidence only", prefix)
			}
		} else if result.NoChange != nil {
			v.issue("No-change evidence requires the no_change outcome", prefix)
		}
		if result.Outcome == "flaky_resolved" {
			if result.Stage != "development" || result.AttemptID == nil || result.FlakyFlag == nil ||
				result.FlakyVerdict == nil || result.ReportMarkdown == nil || result.Wait != nil ||
				result.Question != nil || result.PRURL != nil || result.Candidate != nil ||
				result.ReviewedCandidate != nil || result.ReviewNotes != nil || result.ReportRevision != nil ||
				result.ReportReviewNotes != nil || result.FailureReason != nil || result.RetryAfterSeconds != nil {
				v.issue("A flaky resolution requires a development attempt, flag, verdict and evidence report, without other result evidence", prefix)
			}
		} else if result.FlakyFlag != nil || result.FlakyVerdict != nil {
			v.issue("Flaky resolution fields require the flaky_resolved outcome", prefix)
		}
		deliveryControl := result.Stage == "delivery" && result.AttemptID == nil
		if result.DecisionHead != nil && !(deliveryControl && (result.Outcome == "needs_input" || result.Outcome == "question_obsolete")) {
			v.issue("An exact decision head is only accepted for an attempt-free delivery question or its retirement", prefix)
		}
		switch result.Outcome {
		case "external_wait":
			if result.Question != nil {
				v.issue("Omit question to record or clear an external hold; use needs_input to ask a question", location(prefix, "question"))
			}
			if result.AttemptID != nil && result.Wait == nil {
				v.issue("To record a hold with an open attempt, supply wait.reason and wait.trigger. To clear a hold, omit attempt_id after the attempt ends", location(prefix, "wait"))
			}
		case "question_obsolete":
			if !deliveryControl || result.Question != nil || result.DecisionHead == nil || result.Wait == nil {
				v.issue("An obsolete-question result requires attempt-free delivery with a head, reason and trigger", prefix)
			}
		default:
			if result.AttemptID == nil && !(deliveryControl && result.Outcome == "needs_input" && result.Question != nil) {
				v.issue("Value error, An attempt is required except for a delivery question", prefix)
			}
		}
	}
	return result, v.issues
}

func ValidateAttemptEvent(value any, keys []string) (AttemptEvent, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return AttemptEvent{}, modelIssue(prefix)
	}
	v, result := validator{}, AttemptEvent{}
	if x, ok := v.required(body, "expected_version", prefix); ok {
		result.ExpectedVersion = v.strictInteger(x, location(prefix, "expected_version"), 1)
	}
	if x, ok := body["attempt_id"]; ok && x != nil {
		result.AttemptID = v.text(x, location(prefix, "attempt_id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "stage", prefix); ok {
		result.Stage = v.choice(x, location(prefix, "stage"), stages)
	}
	v.extras(keys, []string{"expected_version", "attempt_id", "stage"}, prefix)
	return result, v.issues
}
