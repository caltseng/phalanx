package application

import (
	"github.com/caltseng/phalanx/server/internal/storage"
)

type resolved struct {
	UpstreamID       string    `json:"upstream_id"`
	Milestone        string    `json:"milestone"`
	ExecutionID      string    `json:"execution_id"`
	Reference        string    `json:"reference"`
	Revision         string    `json:"revision"`
	ReviewedRevision *Revision `json:"reviewed_revision"`
}

type unmet struct {
	UpstreamID  string  `json:"upstream_id"`
	Milestone   string  `json:"milestone"`
	ExecutionID *string `json:"execution_id"`
	Reason      string  `json:"reason"`
	Stranded    bool    `json:"stranded,omitempty"`
}

type checkInReceipt struct {
	UpstreamID        string                 `json:"upstream_id"`
	PRURL             *string                `json:"pr_url"`
	MergedHead        *string                `json:"merged_head"`
	MergeCommit       *string                `json:"merge_commit"`
	IndependentReview *storage.ReviewVerdict `json:"independent_review"`
	Verified          bool                   `json:"verified"`
}

func checkInReceipts(tx storage.Tx, itemID string) ([]checkInReceipt, error) {
	links, err := tx.Dependencies(itemID)
	if err != nil {
		return nil, err
	}
	receipts := []checkInReceipt{}
	for _, link := range links {
		if link.Milestone != string(MergedTarget) {
			continue
		}
		receipt := checkInReceipt{UpstreamID: link.UpstreamID}
		if link.ExecutionID != nil {
			state, err := readState([]byte(*link.State))
			if err != nil {
				return nil, err
			}
			receipt.PRURL = state.PrimaryPR
			if state.Status == Completed && state.FinalOutput != nil && state.FinalOutput.PR != nil {
				pr := state.FinalOutput.PR
				receipt.PRURL = &pr.URL
				if present(pr.MergeCommit) && pr.Revision.Head != "" {
					receipt.MergedHead, receipt.MergeCommit = &pr.Revision.Head, pr.MergeCommit
					receipt.IndependentReview, err = tx.LatestIndependentReview(*link.ExecutionID, pr.URL, pr.Revision.Head)
					if err != nil {
						return nil, err
					}
					receipt.Verified = receipt.IndependentReview != nil && receipt.IndependentReview.Verdict == "APPROVE"
				}
			}
		}
		receipts = append(receipts, receipt)
	}
	return receipts, nil
}

func unmetDependencies(tx storage.Tx, itemID string) ([]unmet, error) {
	_, unmet, err := resolveDependencies(tx, itemID)
	return unmet, err
}

func resolveDependencies(tx storage.Tx, itemID string) ([]resolved, []unmet, error) {
	links, err := tx.Dependencies(itemID)
	if err != nil {
		return nil, nil, err
	}
	return resolveLinks(tx, links)
}

func dependencyClosing(state State) Status {
	if state.Stopping != nil {
		return *state.Stopping
	}
	if state.PendingOutput != nil && *state.PendingOutput != Completed {
		return *state.PendingOutput
	}
	if state.Status == Failed || state.Status == Cancelled {
		return state.Status
	}
	return ""
}

func resolveLinks(tx storage.Tx, links []storage.Dependency) ([]resolved, []unmet, error) {
	result := []unmet{}
	resolved := []resolved{}
	for _, link := range links {
		if link.ExecutionID == nil {
			result = append(result, unmet{link.UpstreamID, link.Milestone, nil, "Prerequisite execution is missing. Repair or replace it.", true})
			continue
		}
		state, err := readState([]byte(*link.State))
		if err != nil {
			return nil, nil, err
		}
		var pr *PullRequest
		var report *StoredReport
		if state.FinalOutput != nil {
			pr, report = state.FinalOutput.PR, state.FinalOutput.Report
		}
		reason := "Waiting for prerequisite milestone " + link.Milestone
		stranded := state.Status == Completed
		if closing := dependencyClosing(state); closing != "" {
			stranded = true
			reason = "Prerequisite status is " + string(closing) + ". Rerun or replace the prerequisite."
		} else if state.PendingOutput != nil && *state.PendingOutput == Completed {
			reason = "Waiting for prerequisite report finalization"
		} else if link.Milestone == "report" {
			if state.Status == Completed && state.Target == ReportTarget && report != nil && present(report.DraftRevision) && link.ReportExists {
				resolved = append(resolved, resolvedDependency(link.Link, *link.ExecutionID, report.Reference, *report.DraftRevision, nil))
				continue
			}
			if stranded {
				reason = "Prerequisite completed without a stored report. Rerun or replace the prerequisite."
			}
		} else if link.Milestone == "checked_in" {
			if state.Status == Completed && pr != nil && present(pr.MergeCommit) {
				resolved = append(resolved, resolvedDependency(link.Link, *link.ExecutionID, pr.URL, *pr.MergeCommit, &pr.Revision))
				continue
			}
			if state.Status == Completed {
				if state.Stage == Delivery && state.ReadyRevision != nil && pr != nil && !pr.Draft {
					stranded = false
					reason = "Waiting for prerequisite's primary PR to merge at its verified head or a descendant"
				} else {
					reason = "Prerequisite completed without check-in. Rerun it with check-in or replace it."
				}
			}
		} else if state.Status == Completed && pr != nil && !pr.Draft {
			resolved = append(resolved, resolvedDependency(link.Link, *link.ExecutionID, pr.URL, pr.Revision.Head, &pr.Revision))
			continue
		} else if state.Status == Completed && pr != nil && pr.Draft {
			reason = "Prerequisite completed as a draft, not ready for check-in. Rerun or replace it."
		} else if state.Status == Completed {
			reason = "Prerequisite completed without a ready PR. Rerun or replace it."
		} else if state.Stage == Delivery && state.ReadyRevision != nil && present(state.PrimaryPR) && state.Candidate != nil && state.ReadyRevision.Head == *state.Candidate {
			superseded, err := readinessSuperseded(tx, *link.ExecutionID, state.ReadyRevision.Head)
			if err != nil {
				return nil, nil, err
			}
			if !superseded {
				resolved = append(resolved, resolvedDependency(link.Link, *link.ExecutionID, *state.PrimaryPR, state.ReadyRevision.Head, state.ReadyRevision))
				continue
			}
		}
		if !stranded && state.PendingOutput == nil && link.Milestone != "report" {
			prURL := state.PrimaryPR
			if pr != nil {
				prURL = &pr.URL
			}
			if present(prURL) {
				offBase, err := tx.HasObservedOffBasePRMerge(*link.ExecutionID, *prURL)
				if err != nil {
					return nil, nil, err
				}
				if offBase {
					stranded = true
					reason = "Prerequisite's primary PR merged into the wrong branch. Rerun or replace the prerequisite."
				}
			}
		}
		result = append(result, unmet{link.UpstreamID, link.Milestone, link.ExecutionID, reason, stranded})
	}
	return resolved, result, nil
}

func resolvedDependency(link storage.Link, executionID, reference, revision string, reviewed *Revision) resolved {
	return resolved{link.UpstreamID, link.Milestone, executionID, reference, revision, reviewed}
}
