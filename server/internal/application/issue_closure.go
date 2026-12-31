package application

import (
	"context"
	"encoding/json"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	issueClosureLease = 15 * time.Minute
	issueClosurePage  = 50
)

func (a *App) IssueClosures(ctx context.Context, repositoryID, after string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		items, err := tx.IssueClosureCandidates(repositoryID, after, timestamp(a.Clock().Add(-issueClosureLease)), issueClosurePage+1)
		if err != nil {
			return err
		}
		result = closurePage(items)
		return nil
	})
	return result, err
}

type issueClosurePageResult struct {
	Items      []storage.IssueClosureCandidate `json:"items"`
	NextCursor *string                         `json:"next_cursor"`
}

func closurePage(items []storage.IssueClosureCandidate) issueClosurePageResult {
	var next *string
	if len(items) > issueClosurePage {
		items = items[:issueClosurePage]
		next = &items[len(items)-1].ExecutionID
	}
	return issueClosurePageResult{Items: items, NextCursor: next}
}

func (a *App) IssueClosureDiscovery(ctx context.Context, repositoryIDs []string) (any, error) {
	result := make(map[string]issueClosurePageResult, len(repositoryIDs))
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		pages, err := tx.IssueClosureFirstPages(repositoryIDs, timestamp(a.Clock().Add(-issueClosureLease)), issueClosurePage+1)
		if err != nil {
			return err
		}
		for repositoryID, items := range pages {
			result[repositoryID] = closurePage(items)
		}
		return nil
	})
	return result, err
}

type issueClosureDetails struct {
	ClaimID            string                `json:"claim_id"`
	CommentReservation string                `json:"comment_reservation,omitempty"`
	Outcome            string                `json:"outcome,omitempty"`
	Reason             string                `json:"reason"`
	Issue              *contract.SourceIssue `json:"source_issue,omitempty"`
	PRURL              string                `json:"pr_url,omitempty"`
}

func (a *App) IssueClosure(ctx context.Context, itemID, executionID string, request contract.IssueClosure) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row, err := executionRow(tx, itemID, executionID)
		if err != nil {
			return err
		}
		state, err := readState(row.State)
		if err != nil {
			return err
		}
		if state.Status != Completed || state.Target != MergedTarget || state.Stage != Delivery ||
			state.PublicationMode != ReadyMode || state.FinalOutput == nil || state.FinalOutput.PR == nil {
			return &Conflict{"Issue closure requires a checked-in execution"}
		}
		pull := state.FinalOutput.PR
		if !pull.Closed || pull.Draft || !present(pull.MergeCommit) || !sameText(state.PrimaryPR, &pull.URL) {
			return &Conflict{"Issue closure requires its verified primary PR merge"}
		}
		item, err := tx.Item(itemID)
		if err != nil {
			return err
		}
		var scope struct {
			SourceIssue  *contract.SourceIssue `json:"source_issue"`
			TargetBranch *string               `json:"target_branch"`
		}
		if err := json.Unmarshal([]byte(item.Request), &scope); err != nil {
			return err
		}
		repository, err := tx.Repository(item.RepositoryID)
		if err != nil {
			return err
		}
		name := githubRepository(repository.Remote)
		if issue := scope.SourceIssue; issue == nil || name == nil || issue.Number < 1 || !strings.EqualFold(*name, issue.Repository) {
			return &Conflict{"Issue closure requires the item's registered source issue"}
		}
		event, raw, created, err := tx.LatestIssueClosure(executionID)
		if err != nil {
			return err
		}
		var previous issueClosureDetails
		if event != "" {
			if err := json.Unmarshal([]byte(raw), &previous); err != nil {
				return err
			}
		}
		now := a.Clock()
		leaseActive := event == "issue_closure_claimed" && created > timestamp(now.Add(-issueClosureLease))
		expires := timestamp(now.Add(issueClosureLease))
		appendClaim := func(commentReservation, reason string) error {
			details, err := contract.Canonical(issueClosureDetails{
				ClaimID: request.ClaimID, CommentReservation: commentReservation, Reason: reason,
			})
			if err != nil {
				return err
			}
			return tx.AppendAuditEvent(row, "issue_closure_claimed", details, timestamp(now))
		}
		if request.ReserveComment != nil {
			if !leaseActive || request.ClaimID != previous.ClaimID {
				return &Conflict{"Issue closure comment reservation requires its active claim"}
			}
			if !*request.ReserveComment {
				if previous.CommentReservation != request.ClaimID {
					return &Conflict{"Only the active claim that reserved the comment can release it"}
				}
				result = map[string]any{"reserved": false}
				return appendClaim("", "PR-linked comment reservation released after GitHub rate limit")
			}
			// A lost reply is not permission to repeat a non-idempotent GitHub POST.
			if previous.CommentReservation != "" {
				result = map[string]any{"reserved": false}
				return nil
			}
			result = map[string]any{"reserved": true, "expires_at": expires}
			return appendClaim(request.ClaimID, "PR-linked comment attempt reserved")
		}
		if request.Outcome == "" {
			if event == "issue_closure" || leaseActive && request.ClaimID != previous.ClaimID {
				result = map[string]any{"claimed": false}
				return nil
			}
			if leaseActive {
				stamp, err := time.Parse(time.RFC3339Nano, created)
				if err != nil {
					return err
				}
				expires = timestamp(stamp.Add(issueClosureLease))
			} else {
				if err := appendClaim(previous.CommentReservation, "Source issue reconciliation started"); err != nil {
					return err
				}
			}
			result = map[string]any{"claimed": true, "source_issue": scope.SourceIssue, "pull": pull,
				"target_branch": scope.TargetBranch, "expires_at": expires}
			return nil
		}
		if event == "issue_closure" && previous.ClaimID == request.ClaimID && previous.Outcome == request.Outcome &&
			previous.Reason == request.Reason {
			result = map[string]any{"recorded": false}
			return nil
		}
		if !leaseActive || previous.ClaimID != request.ClaimID {
			return &Conflict{"Issue closure claim was completed or expired"}
		}
		details, err := contract.Canonical(issueClosureDetails{
			ClaimID: request.ClaimID, Outcome: request.Outcome, Reason: request.Reason, Issue: scope.SourceIssue, PRURL: pull.URL,
		})
		if err != nil {
			return err
		}
		result = map[string]any{"recorded": true}
		return tx.AppendAuditEvent(row, "issue_closure", details, timestamp(now))
	})
	return result, err
}
