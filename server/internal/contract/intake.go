// Package contract owns request validation and historical receipt canonicalization.
package contract

import (
	"fmt"
	"regexp"
	"strings"
	"unicode/utf8"
)

const IdentifierPattern = `^[A-Za-z0-9_-]{1,100}$`

// RepositoryReferencePattern accepts a registered repository ID or a GitHub owner/name.
const RepositoryReferencePattern = `^(?:[A-Za-z0-9_-]{1,100}|[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100})$`
const labelPattern = `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`

type textPattern struct {
	source string
	*regexp.Regexp
}

var (
	identifier  = compileTextPattern(IdentifierPattern)
	repoRef     = compileTextPattern(RepositoryReferencePattern)
	label       = compileTextPattern(labelPattern)
	flagKind    = compileTextPattern(FlagKindPattern)
	flagSubject = compileTextPattern(FlagSubjectPattern)
	nonce       = compileTextPattern(NoncePattern)
	urlText     = compileTextPattern(URLPattern)
	sha         = compileTextPattern(SHAPattern)
	revision    = compileTextPattern(RevisionPattern)
	pullURL     = compileTextPattern(PullURLPattern)
	scoutLogin  = compileTextPattern(ScoutLoginPattern)
	scoutAuthor = compileTextPattern(ScoutAuthorPattern)
	githubName  = compileTextPattern(`(?i)^[a-z0-9_.-]+/[a-z0-9_.-]+$`)
	usageAmount = compileTextPattern(UsageAmountPattern)
	nonspace    = compileTextPattern(`\S`)
	singleLine  = compileTextPattern(`^[^\r\n]+$`)
)

type Prerequisite struct {
	UpstreamID string `json:"upstream_id"`
	Milestone  string `json:"milestone"`
}

type SourceIssue struct {
	Repository string `json:"repository"`
	Number     int64  `json:"number"`
}

type Intake struct {
	RepositoryID       string             `json:"repository_id"`
	Goal               string             `json:"goal"`
	Target             string             `json:"target"`
	ContextLinks       []string           `json:"context_links"`
	AcceptanceCriteria []string           `json:"acceptance_criteria"`
	TargetBranch       *string            `json:"target_branch"`
	Priority           string             `json:"priority"`
	Label              *string            `json:"label"`
	Dependencies       []Prerequisite     `json:"dependencies"`
	PublicationMode    string             `json:"publication_mode"`
	SourceIssue        *SourceIssue       `json:"source_issue,omitempty"`
	QuarantineMonitor  *QuarantineMonitor `json:"quarantine_monitor,omitempty"`
	// Actor is the authenticated principal set by the HTTP layer, never the request body.
	Actor string `json:"-"`
}

type Registration struct {
	ID     string `json:"id"`
	Remote string `json:"remote"`
}

type Issue struct {
	Loc []any  `json:"loc"`
	Msg string `json:"msg"`
}

type validator struct {
	issues []Issue
}

func (v *validator) issue(message string, loc []any) {
	v.issues = append(v.issues, Issue{Loc: loc, Msg: message})
}

func location(prefix []any, field any) []any {
	return append(append([]any{}, prefix...), field)
}

func (v *validator) required(body map[string]any, field string, prefix []any) (any, bool) {
	value, ok := body[field]
	if !ok {
		v.issue("Field required", location(prefix, field))
	}
	return value, ok
}

func (v *validator) text(value any, loc []any, strip bool, min, max int, pattern *textPattern) string {
	text, ok := value.(string)
	if !ok {
		v.issue("Input should be a valid string", loc)
		return ""
	}
	if strip {
		text = strings.TrimSpace(text)
	}
	size := utf8.RuneCountInString(text)
	if min > 0 && size < min {
		v.issue(fmt.Sprintf("String should have at least %d character", min), loc)
	} else if max > 0 && size > max {
		v.issue(fmt.Sprintf("String should have at most %d characters", max), loc)
	} else if pattern != nil && !pattern.MatchString(text) {
		v.issue(fmt.Sprintf("String should match pattern '%s'", pattern.source), loc)
	}
	return text
}

func compileTextPattern(pattern string) *textPattern {
	return &textPattern{source: pattern, Regexp: regexp.MustCompile(validationPatternSource(pattern))}
}

func validationPatternSource(pattern string) string {
	// Rust/Pydantic's \S uses Unicode White_Space; Go's Perl class is ASCII.
	const atom = `[^\x09-\x0d\x20\x85\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}]`
	pattern = strings.ReplaceAll(pattern, `\S`, atom)
	// Go RE2 caps individual repetition bounds at 1000.
	pattern = strings.ReplaceAll(pattern, atom+"{1,2000}", atom+"{1,1000}"+atom+"{0,1000}")
	return pattern
}

func (v *validator) choice(value any, loc []any, choices []string) string {
	text, ok := value.(string)
	if ok {
		for _, choice := range choices {
			if choice == text {
				return text
			}
		}
	}
	quoted := make([]string, len(choices))
	for i, choice := range choices {
		quoted[i] = "'" + choice + "'"
	}
	expected := strings.Join(quoted[:len(quoted)-1], ", ") + " or " + quoted[len(quoted)-1]
	v.issue("Input should be "+expected, loc)
	return ""
}

func (v *validator) list(value any, loc []any, limit int, validate func(any, []any)) bool {
	values, ok := value.([]any)
	if !ok {
		v.issue("Input should be a valid list", loc)
		return false
	}
	start := len(v.issues)
	for i, entry := range values {
		validate(entry, location(loc, i))
	}
	// Pydantic validates elements before checking the collection bound.
	if limit > 0 && len(v.issues) == start && len(values) > limit {
		v.tooLong(loc, limit, len(values))
	}
	return true
}

func (v *validator) texts(value any, loc []any, limit int) []string {
	result := []string{}
	if !v.list(value, loc, limit, func(entry any, at []any) {
		result = append(result, v.text(entry, at, true, 1, 16000, nil))
	}) {
		return nil
	}
	return result
}

func (v *validator) tooLong(loc []any, limit, length int) {
	v.issue(fmt.Sprintf("List should have at most %d items after validation, not %d", limit, length), loc)
}

func (v *validator) extras(keys, allowed []string, prefix []any) {
	for _, key := range keys {
		found := false
		for _, field := range allowed {
			if key == field {
				found = true
				break
			}
		}
		if !found {
			v.issue("Extra inputs are not permitted", location(prefix, key))
		}
	}
}

func object(value any) (map[string]any, bool) {
	body, ok := value.(map[string]any)
	return body, ok
}

func ObjectValues(value any) (map[string]any, bool) {
	return object(value)
}

func modelIssue(prefix []any) []Issue {
	return []Issue{{Loc: prefix, Msg: "Input should be a valid object"}}
}

var targets = []string{"report", "ready_for_check_in", "checked_in"}

func ValidateIntake(value any, keys []string) (Intake, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return Intake{}, modelIssue(prefix)
	}
	v := validator{}
	result := Intake{Target: "checked_in", ContextLinks: []string{}, AcceptanceCriteria: []string{}, Dependencies: []Prerequisite{}, Priority: "normal", PublicationMode: "ready"}
	if x, ok := v.required(body, "repository_id", prefix); ok {
		result.RepositoryID = v.text(x, location(prefix, "repository_id"), false, 0, 0, repoRef)
	}
	if x, ok := v.required(body, "goal", prefix); ok {
		result.Goal = v.text(x, location(prefix, "goal"), true, 1, 16000, nil)
	}
	if x, ok := body["target"]; ok {
		result.Target = v.choice(x, location(prefix, "target"), targets)
	}
	if x, ok := body["context_links"]; ok {
		result.ContextLinks = v.texts(x, location(prefix, "context_links"), 50)
	}
	if x, ok := body["acceptance_criteria"]; ok {
		result.AcceptanceCriteria = v.texts(x, location(prefix, "acceptance_criteria"), 50)
	}
	if x, ok := body["target_branch"]; ok && x != nil {
		text := v.text(x, location(prefix, "target_branch"), true, 1, 16000, nil)
		result.TargetBranch = &text
	}
	if x, ok := body["priority"]; ok {
		result.Priority = v.choice(x, location(prefix, "priority"), []string{"low", "normal", "urgent"})
	}
	if x, ok := body["label"]; ok && x != nil {
		text := v.text(x, location(prefix, "label"), false, 0, 0, label)
		result.Label = &text
	}
	if x, ok := body["dependencies"]; ok {
		if dependencies := v.prerequisites(x, location(prefix, "dependencies")); dependencies != nil {
			result.Dependencies = dependencies
		}
	}
	if x, ok := body["publication_mode"]; ok {
		result.PublicationMode = v.choice(x, location(prefix, "publication_mode"), []string{"ready", "draft"})
	}
	if x, ok := body["source_issue"]; ok {
		at := location(prefix, "source_issue")
		if issue, valid := object(x); valid {
			result.SourceIssue = &SourceIssue{}
			if repo, ok := v.required(issue, "repository", at); ok {
				result.SourceIssue.Repository = strings.ToLower(v.text(repo, location(at, "repository"), false, 1, 150, githubName))
			}
			if number, ok := v.required(issue, "number", at); ok {
				where := location(at, "number")
				n := v.positive(number, where)
				if n != "" {
					value, err := n.Int64()
					if err != nil {
						v.issue("Issue number is out of range", where)
					}
					result.SourceIssue.Number = value
				}
			}
			v.extras(ObjectKeys(issue), []string{"repository", "number"}, at)
		} else {
			v.issue("Input should be a valid object", at)
		}
	}
	if x, ok := body["quarantine_monitor"]; ok {
		result.QuarantineMonitor = v.quarantineMonitor(x, location(prefix, "quarantine_monitor"))
		if result.Target != "checked_in" || result.PublicationMode != "ready" {
			v.issue("Quarantine monitors require ready checked_in work", location(prefix, "quarantine_monitor"))
		}
		if result.TargetBranch != nil && *result.TargetBranch != "main" {
			v.issue("Quarantine monitors require the main branch", location(prefix, "target_branch"))
		}
	}
	v.extras(keys, []string{"repository_id", "goal", "target", "context_links", "acceptance_criteria", "target_branch", "priority", "label", "dependencies", "publication_mode", "source_issue", "quarantine_monitor"}, prefix)
	if len(v.issues) == 0 && result.Target == "report" && result.PublicationMode == "draft" {
		v.issue("Value error, Draft publication requires a PR target", prefix)
	}
	return result, v.issues
}

func ValidateRegistration(value any, keys []string) (Registration, []Issue) {
	body, ok := object(value)
	prefix := []any{"body"}
	if !ok {
		return Registration{}, modelIssue(prefix)
	}
	v := validator{}
	result := Registration{}
	if x, ok := v.required(body, "id", prefix); ok {
		result.ID = v.text(x, location(prefix, "id"), false, 0, 0, identifier)
	}
	if x, ok := v.required(body, "remote", prefix); ok {
		result.Remote = v.text(x, location(prefix, "remote"), true, 1, 16000, nil)
	}
	v.extras(keys, []string{"id", "remote"}, prefix)
	return result, v.issues
}

func ValidateIdentifier(text string, name string) []Issue {
	if identifier.MatchString(text) {
		return nil
	}
	return []Issue{{Loc: []any{"path", name}, Msg: "String should match pattern '" + IdentifierPattern + "'"}}
}

func ValidateKey(key string) []Issue {
	v := validator{}
	v.text(key, []any{"header", "Idempotency-Key"}, false, 1, 200, nil)
	return v.issues
}

// Material includes all validated defaults and explicit nulls. Only intake's
// internal compatibility fingerprint adds the removed field.
func (request Intake) Material() map[string]any {
	var branch, label any
	if request.TargetBranch != nil {
		branch = *request.TargetBranch
	}
	if request.Label != nil {
		label = *request.Label
	}
	result := map[string]any{
		"repository_id": request.RepositoryID, "goal": request.Goal, "target": request.Target,
		"context_links": request.ContextLinks, "acceptance_criteria": request.AcceptanceCriteria,
		"target_branch": branch, "priority": request.Priority, "label": label,
		"dependencies": request.Dependencies, "publication_mode": request.PublicationMode,
	}
	if request.SourceIssue != nil {
		result["source_issue"] = request.SourceIssue
	}
	if request.QuarantineMonitor != nil {
		result["quarantine_monitor"] = request.QuarantineMonitor
	}
	return result
}
