package application

import (
	"context"
	"encoding/json"
	"sort"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	mergeRequested = "requested"
	mergeStarted   = "started"
	mergeMerged    = "merged"
	mergeRefused   = "refused"

	hostMergeAuthorizationFlag = "host_merge_authorization"
	hostMergeUnconfiguredFlag  = "host_merge_unconfigured"
)

// AuthorizeMerge records the owner's permission. Only the HTTP owner policy reaches it; actor is
// the authenticated principal.
func (a *App) AuthorizeMerge(ctx context.Context, request contract.MergeAuthorization, actor string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		row := storage.MergeAuthorization{GrantedBy: actor, GrantedAt: timestamp(a.Clock())}
		switch {
		case request.ItemID != nil:
			execution, state, err := mergeableItem(tx, *request.ItemID)
			if err != nil {
				return err
			}
			row.Scope, row.Subject, row.Head = "pull_request", *state.PrimaryPR, state.Candidate
			handoff, err := tx.Handoff(execution.ID)
			if err != nil {
				return err
			}
			if present(handoff) {
				row.Head = handoff
			}
		case request.RepositoryID != nil:
			if _, err := tx.Repository(*request.RepositoryID); err == storage.ErrNotFound {
				return &Missing{"Repository not registered"}
			} else if err != nil {
				return err
			}
			row.Scope, row.Subject = "repository", *request.RepositoryID
		default:
			row.Scope, row.Subject = "runtime", *request.Runtime
		}
		active, err := tx.ActiveMergeAuthorization(row.Scope, row.Subject)
		if err != nil || active != nil {
			result = active
			return err
		}
		if row.ID, err = a.ID(); err != nil {
			return err
		}
		result = row
		return tx.InsertMergeAuthorization(row)
	})
	return result, err
}

// mergeableItem returns an item's current execution if it has a primary PR that could be merged.
func mergeableItem(tx storage.Tx, itemID string) (storage.Execution, State, error) {
	row, err := tx.CurrentExecution(itemID)
	if err == storage.ErrNotFound {
		return row, State{}, &Missing{"Work item not found"}
	}
	if err != nil {
		return row, State{}, err
	}
	state, err := readState(row.State)
	if err != nil {
		return row, state, err
	}
	if Terminal(state.Status) || state.Stage != Delivery || !present(state.PrimaryPR) ||
		state.Target != MergedTarget || state.PublicationMode != ReadyMode {
		return row, state, &Conflict{"Only an open checked_in item with a ready primary PR can be allowed to merge"}
	}
	return row, state, nil
}

func (a *App) WithdrawMergeAuthorization(ctx context.Context, request contract.MergeWithdrawal, actor string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if err := tx.WithdrawMergeAuthorization(request.ID, actor, timestamp(a.Clock())); err != nil {
			return err
		}
		row, err := tx.MergeAuthorization(request.ID)
		if err == nil && row == nil {
			return &Missing{"Merge authorization not found"}
		}
		result = row
		return err
	})
	return result, err
}

type openMergeRequest struct {
	storage.MergeRequest
	Authorization *storage.MergeAuthorization `json:"authorization"`
	RepositoryID  string                      `json:"repository_id"`
	TargetBranch  *string                     `json:"target_branch"`
	SourceIssue   *contract.SourceIssue       `json:"source_issue"`
	// Blocked says why the request cannot merge now, whoever authorized it.
	Blocked *string `json:"blocked"`
}

// inspectMergeRequest reads the request's current authority and Phalanx gates in this transaction.
func inspectMergeRequest(tx storage.Tx, request storage.MergeRequest) (openMergeRequest, error) {
	result := openMergeRequest{MergeRequest: request}
	blocked := func(err error) (openMergeRequest, error) {
		refusal, ok := err.(*Conflict)
		if !ok {
			return result, err
		}
		result.Blocked = &refusal.Message
		return result, nil
	}
	item, err := tx.Item(request.ItemID)
	if err != nil {
		return result, err
	}
	result.RepositoryID = item.RepositoryID
	var scope struct {
		TargetBranch *string               `json:"target_branch"`
		SourceIssue  *contract.SourceIssue `json:"source_issue"`
	}
	if err := json.Unmarshal([]byte(item.Request), &scope); err != nil {
		return result, err
	}
	result.TargetBranch, result.SourceIssue = scope.TargetBranch, scope.SourceIssue
	row, err := tx.Execution(request.ItemID, request.ExecutionID)
	if err != nil {
		return result, err
	}
	state, err := readState(row.State)
	if err != nil {
		return result, err
	}
	writer, err := tx.OpenWriterRecord(row.ID)
	if err != nil {
		return result, err
	}
	if writer == nil || writer.ConfirmedAt == nil {
		return blocked(&Conflict{"The writer that requested this merge has ended"})
	}
	for _, scope := range [][2]string{{"pull_request", request.PRURL}, {"repository", item.RepositoryID}, {"runtime", writer.Runtime}} {
		result.Authorization, err = tx.ActiveMergeAuthorization(scope[0], scope[1])
		if err != nil {
			return result, err
		}
		if result.Authorization != nil {
			break
		}
	}
	return blocked(hostMergeGate(tx, *writer, row, state, request.PRURL, request.Head))
}

// hostMergeGate applies the writer's own pre-merge check and the stops and prerequisites its status
// shows, and always requires an independent approval of the exact head.
func hostMergeGate(tx storage.Tx, writer storage.WriterRecord, row storage.Execution, state State, url, head string) error {
	if Terminal(state.Status) || state.Stopping != nil || state.PendingOutput != nil || state.Stage != Delivery ||
		!sameText(state.PrimaryPR, &url) {
		return &Conflict{"The execution is stopping, finished or no longer delivering this PR"}
	}
	pending, err := unmetDependencies(tx, writer.ItemID)
	if err != nil {
		return err
	}
	if len(pending) != 0 {
		return &Conflict{"A prerequisite of this item has not reached its milestone: " + pending[0].Reason}
	}
	if err := preMergeGate(tx, writer, row, state, head, false); err != nil {
		return err
	}
	// The host acts for the writer, so a review the writer never declared must not be skipped.
	approved, err := tx.IndependentReviewApproved(row.ID, url, head, nil)
	if err == nil && !approved {
		err = &Conflict{"No recorded independent APPROVE verdict for exact head " + head}
	}
	return err
}

// hostMergeCaptains lists the live Captains allowed to answer an execution's merge request, and those
// of them whose machine can: its configuration has the repository and its workspace is writable.
func hostMergeCaptains(tx storage.Tx, executionID, repositoryID string, live map[string]storage.Captain,
	now time.Time) (allowed, able []string, err error) {
	allowed, able = []string{}, []string{}
	for id, captain := range live {
		err := requireHandoffCaptain(tx, executionID, id, now)
		if _, refused := err.(*Conflict); refused {
			continue
		}
		if err != nil {
			return nil, nil, err
		}
		allowed = append(allowed, id)
		pickup, err := captainPickup(captain)
		if err != nil {
			return nil, nil, err
		}
		_, configured := pickup.Repositories[repositoryID]
		// A Captain that has not reported its configuration yet does so on its next wake.
		unreported := pickup.CharterRepositories == nil && len(pickup.Repositories) == 0
		if (configured || unreported) && !pickup.WorkspaceReadOnly {
			able = append(able, id)
		}
	}
	sort.Strings(allowed)
	sort.Strings(able)
	return allowed, able, nil
}

// pendingMergeRequest adds the Captains whose wake should list the request.
type pendingMergeRequest struct {
	openMergeRequest
	CaptainIDs []string `json:"captain_ids"`
}

// MergeAuthorizations lists the owner's choices and the requests still waiting for the host.
func (a *App) MergeAuthorizations(ctx context.Context) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		authorizations, err := tx.MergeAuthorizations(200)
		if err != nil {
			return err
		}
		rows, err := tx.OpenMergeRequests("")
		if err != nil {
			return err
		}
		now := a.Clock().UTC()
		_, live, err := liveSnapshot(tx, now)
		if err != nil {
			return err
		}
		requests := make([]pendingMergeRequest, 0, len(rows))
		for _, row := range rows {
			request, err := inspectMergeRequest(tx, row)
			if err != nil {
				return err
			}
			_, able, err := hostMergeCaptains(tx, row.ExecutionID, request.RepositoryID, live, now)
			if err != nil {
				return err
			}
			requests = append(requests, pendingMergeRequest{request, able})
		}
		result = map[string]any{"authorizations": authorizations, "requests": requests}
		return nil
	})
	return result, err
}

// WriterMergeRequest records that a writer without GitHub access wants the host to merge its exact
// reviewed head. Repeating it returns the same request, so each attempt is not a new owner question.
func (a *App) WriterMergeRequest(ctx context.Context, writerID string, request contract.ReviewHead) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		writer, row, state, err := reviewContext(tx, writerID, request)
		if err != nil {
			return err
		}
		if err := hostMergeGate(tx, writer, row, state, *state.PrimaryPR, request.Head); err != nil {
			return err
		}
		latest, err := tx.LatestMergeRequest(row.ID)
		if err != nil {
			return err
		}
		now := timestamp(a.Clock())
		if latest != nil {
			open := latest.Status == mergeRequested || latest.Status == mergeStarted
			if latest.PRURL == *state.PrimaryPR && latest.Head == request.Head && (open || latest.Status == mergeMerged) {
				result, err = inspectMergeRequest(tx, *latest)
				return err
			}
			if open {
				reason := "Replaced by a request for head " + request.Head
				latest.Status, latest.Reason, latest.UpdatedAt = mergeRefused, &reason, now
				if err := tx.UpdateMergeRequest(*latest); err != nil {
					return err
				}
			}
		}
		created := storage.MergeRequest{ExecutionID: row.ID, ItemID: writer.ItemID, PRURL: *state.PrimaryPR,
			Head: request.Head, Status: mergeRequested, RequestedAt: now, UpdatedAt: now}
		if created.ID, err = a.ID(); err != nil {
			return err
		}
		if err := tx.InsertMergeRequest(created); err != nil {
			return err
		}
		result, err = inspectMergeRequest(tx, created)
		return err
	})
	return result, err
}

// HostMerge lets the host claim a request right before its one SHA-bound merge, then record the
// outcome. The claim re-reads the owner's authority and every Phalanx gate in one transaction.
func (a *App) HostMerge(ctx context.Context, itemID, executionID string, request contract.HostMerge) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		if _, err := requireActingCaptain(tx, request.CaptainID, "An ended Captain cannot merge"); err != nil {
			return err
		}
		row, err := tx.MergeRequest(request.RequestID)
		if err != nil {
			return err
		}
		if row == nil || row.ItemID != itemID || row.ExecutionID != executionID {
			return &Missing{"Merge request not found"}
		}
		// Either Captain may record a merge that landed while the owner handed the item on.
		if request.Outcome != mergeMerged {
			if err := requireHandoffCaptain(tx, executionID, request.CaptainID, a.Clock()); err != nil {
				return err
			}
		}
		now := timestamp(a.Clock())
		if request.Outcome == mergeStarted {
			if row.Status != mergeRequested && row.Status != mergeStarted {
				return &Conflict{"This merge request is already " + row.Status}
			}
			current, err := inspectMergeRequest(tx, *row)
			if err != nil {
				return err
			}
			if current.Blocked != nil {
				return &Conflict{*current.Blocked}
			}
			if current.Authorization == nil {
				return &Conflict{"The owner has not authorized host-side merging for this PR"}
			}
			current.Status, current.AuthorizationID, current.CaptainID = mergeStarted, &current.Authorization.ID, &request.CaptainID
			current.UpdatedAt = now
			result = current
			return tx.UpdateMergeRequest(current.MergeRequest)
		}
		if row.Status == mergeMerged {
			if request.Outcome != mergeMerged || !sameText(row.MergeCommit, request.MergeCommit) {
				return &Conflict{"This merge request is already recorded as merged"}
			}
			result = row
			return nil
		}
		if request.Outcome == mergeMerged && row.AuthorizationID == nil {
			return &Conflict{"The host never started this merge request"}
		}
		if request.Outcome == mergeRefused && row.Status == mergeRefused {
			result = row
			return nil
		}
		row.Status, row.MergeCommit, row.Reason = request.Outcome, request.MergeCommit, request.Reason
		row.CaptainID, row.UpdatedAt = &request.CaptainID, now
		if err := tx.UpdateMergeRequest(*row); err != nil {
			return err
		}
		result = row
		if request.Outcome != mergeMerged {
			return nil
		}
		return recordHostMerge(tx, *row, now)
	})
	return result, err
}

func recordHostMerge(tx storage.Tx, request storage.MergeRequest, now string) error {
	authorization, err := tx.MergeAuthorization(*request.AuthorizationID)
	if err != nil {
		return err
	}
	execution, err := tx.Execution(request.ItemID, request.ExecutionID)
	if err != nil {
		return err
	}
	details, err := contract.Canonical(map[string]any{
		"request_id": request.ID, "pr_url": request.PRURL, "head": request.Head, "merge_commit": *request.MergeCommit,
		"captain_id": *request.CaptainID, "authorization_id": authorization.ID, "authorization_scope": authorization.Scope,
		"authorized_by": authorization.GrantedBy, "authorized_at": authorization.GrantedAt,
	})
	if err != nil {
		return err
	}
	return tx.AppendAuditEvent(execution, "host_merge", details, now)
}

// hostMergeFlags gives the owner one action per waiting PR; it clears itself once the owner allows
// the merge or the PR can no longer merge. An allowed merge that no responsible Captain's machine can
// run raises its own flag instead of waiting silently.
func hostMergeFlags(tx storage.Tx, executionID string, live map[string]storage.Captain, now time.Time) ([]FlagView, error) {
	rows, err := tx.OpenMergeRequests(executionID)
	if err != nil {
		return nil, err
	}
	result := []FlagView{}
	for _, row := range rows {
		request, err := inspectMergeRequest(tx, row)
		if err != nil {
			return nil, err
		}
		if request.Blocked != nil {
			continue
		}
		subject := contract.FlagKey{ItemID: row.ItemID, ExecutionID: row.ExecutionID}
		if request.Authorization != nil {
			allowed, able, err := hostMergeCaptains(tx, row.ExecutionID, request.RepositoryID, live, now)
			if err != nil {
				return nil, err
			}
			// Without any live Captain, no_live_captain already says so.
			if len(allowed) != 0 && len(able) == 0 {
				result = append(result, serverFlag(hostMergeUnconfiguredFlag,
					"The allowed merge of "+row.PRURL+" cannot start: repository "+request.RepositoryID+
						" is not configured in a writable workspace on the machine of Captain "+strings.Join(allowed, ", "),
					"Configure the repository there with `python -m phalanx onboard` and heartbeat that Captain. If that isn't "+
						"possible, ask the owner to hand the item to a live Captain that has it", row.RequestedAt, subject, false))
			}
			continue
		}
		result = append(result, serverFlag(hostMergeAuthorizationFlag,
			"Your permission is needed to merge "+row.PRURL+" at "+firstRunes(row.Head, 12)+
				": its writer cannot sign in to GitHub, so the host would merge it",
			"The owner allows this PR in Scribe or runs `phx merge allow --item "+row.ItemID+"`; "+
				"the host still requires every check, review and protection", row.RequestedAt, subject, true))
	}
	return result, nil
}
