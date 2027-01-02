package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

// withBody validates a JSON body, reports path and body issues together, and
// responds with the route's declared success status.
func withBody[T any](validate func(any, []string) (T, []contract.Issue),
	call func(*Handler, *requestState, T) (any, error)) routeHandler {
	return func(h *Handler, w http.ResponseWriter, _ *http.Request, q *requestState) {
		request, issues := validate(q.input, q.keys)
		h.respondValid(w, q, issues, func() (any, error) { return call(h, q, request) })
	}
}

func (h *Handler) respondValid(w http.ResponseWriter, q *requestState, issues []contract.Issue, call func() (any, error)) {
	if issues = append(q.pathIssues, issues...); len(issues) > 0 {
		writeValidationError(w, issues)
		return
	}
	result, err := call()
	h.respond(w, q.route.status(), result, err)
}

func operatorQuery(w http.ResponseWriter, r *http.Request, q *requestState,
	validate func(url.Values) (contract.OperatorQuery, []contract.Issue)) (contract.OperatorQuery, bool) {
	request, issues := validate(r.URL.Query())
	if issues = append(q.pathIssues, issues...); len(issues) > 0 {
		writeValidationError(w, issues)
		return request, false
	}
	return request, true
}

func (h *Handler) serveConditional(w http.ResponseWriter, r *http.Request,
	read func(application.ConditionalRead) (application.OperatorResponse, error)) {
	condition := application.ConditionalRead{Path: r.URL.Path, Query: r.URL.RawQuery, IfNoneMatch: strings.Join(r.Header.Values("If-None-Match"), ",")}
	response, err := read(condition)
	if err != nil {
		h.failure(w, err)
		return
	}
	if response.ETag != "" {
		w.Header().Set("ETag", response.ETag)
		w.Header().Set("Cache-Control", "private, no-cache")
	}
	if response.NotModified {
		w.WriteHeader(304)
		return
	}
	writeJSONValue(w, 200, response.Body, true)
}

func (h *Handler) serveOperatorList(w http.ResponseWriter, r *http.Request, q *requestState) {
	if request, ok := operatorQuery(w, r, q, contract.ValidateOperatorQuery); ok {
		h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
			return h.App.OperatorList(q.ctx, request, c)
		})
	}
}

func (h *Handler) serveOperatorExecutionPages(w http.ResponseWriter, r *http.Request, q *requestState) {
	sections := [...]struct{ name, kind, view string }{
		{"open", "open", ""}, {"awaiting", "closed", "awaiting_merge"}, {"closed", "closed", "recent"},
	}
	if len(r.URL.RawQuery) > 16*1024 {
		writeJSON(w, 400, map[string]string{"detail": "Execution pages query is too large"})
		return
	}
	params, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		writeJSON(w, 400, map[string]string{"detail": "Invalid execution pages request"})
		return
	}
	count := 0
	for _, section := range sections {
		if params.Has(section.name) {
			count++
		}
	}
	if count < 2 {
		writeJSON(w, 400, map[string]string{"detail": "At least two execution pages are required"})
		return
	}
	type page struct {
		Section string `json:"section"`
		Status  int    `json:"status"`
		ETag    string `json:"etag,omitempty"`
		Body    any    `json:"body,omitempty"`
	}
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("Cache-Control", "private, no-store")
	encoder := json.NewEncoder(w)
	controller := http.NewResponseController(w)
	started := false
	for _, section := range sections {
		if !params.Has(section.name) {
			continue
		}
		if q.ctx.Err() != nil {
			return
		}
		raw := params.Get(section.name)
		values, parseErr := url.ParseQuery(raw)
		query, issues := contract.ValidateOperatorQuery(values)
		tag := params.Get(section.name + "_etag")
		result := page{Section: section.name, Status: 422}
		if len(params[section.name]) == 1 && parseErr == nil && len(raw) <= 4096 &&
			len(issues) == 0 && query.Cursor == nil && query.Kind == section.kind &&
			query.ClosedView == section.view && !query.PendingTerminalPR && !query.PendingReadyPR && len(tag) <= 128 {
			// Three serial reads must fit inside the board's 12-second request budget.
			ctx, cancel := context.WithTimeout(q.ctx, 3*time.Second)
			response, readErr := h.App.OperatorList(ctx, query, application.ConditionalRead{
				Path: "/v1/operator/executions", Query: raw, IfNoneMatch: tag,
			})
			timedOut := errors.Is(ctx.Err(), context.DeadlineExceeded)
			cancel()
			if q.ctx.Err() != nil {
				return
			}
			var invalid *application.BadRequest
			switch {
			case timedOut:
				result.Status = 503
			case errors.As(readErr, &invalid):
				result.Status = 400
			case storage.IsBusy(readErr):
				result.Status = 503
			case readErr != nil:
				result.Status = 500
				if h.Logger != nil && q.ctx.Err() == nil {
					h.Logger.Error("Execution page read failed", "section", section.name, "error", readErr)
				}
			case response.NotModified:
				result.Status, result.ETag = 304, response.ETag
			default:
				result.Status, result.ETag, result.Body = 200, response.ETag, response.Body
			}
		}
		if !started {
			w.WriteHeader(http.StatusOK)
			started = true
		}
		// Don't hold the open page behind work for the two history views.
		if encoder.Encode(result) != nil || controller.Flush() != nil {
			return
		}
	}
}

func (h *Handler) serveDeploymentCandidates(w http.ResponseWriter, r *http.Request, q *requestState) {
	if request, ok := operatorQuery(w, r, q, contract.ValidateDeploymentCandidates); ok {
		h.respondValid(w, q, nil, func() (any, error) {
			response, err := h.App.OperatorList(q.ctx, request, application.ConditionalRead{})
			return response.Body, err
		})
	}
}

func (h *Handler) serveOperatorOverview(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
		return h.App.OperatorOverview(q.ctx, c)
	})
}

func (h *Handler) serveOperatorPickupLinks(w http.ResponseWriter, r *http.Request, q *requestState) {
	if request, ok := operatorQuery(w, r, q, contract.ValidateOperatorPage); ok {
		h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
			return h.App.OperatorPickupLinks(q.ctx, request, c)
		})
	}
}

func (h *Handler) serveOperatorItem(w http.ResponseWriter, r *http.Request, q *requestState) {
	h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
		return h.App.OperatorItem(q.ctx, q.route.itemID, c)
	})
}

func (h *Handler) serveOperatorGroup(w http.ResponseWriter, r *http.Request, q *requestState) {
	if request, ok := operatorQuery(w, r, q, contract.ValidateOperatorPage); ok {
		h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
			return h.App.OperatorGroup(q.ctx, q.route.label, request, c)
		})
	}
}

func (h *Handler) serveOperatorTimeline(w http.ResponseWriter, r *http.Request, q *requestState) {
	if request, ok := operatorQuery(w, r, q, contract.ValidateOperatorPage); ok {
		result, err := h.App.OperatorTimeline(q.ctx, q.route.executionID, request)
		h.respond(w, 200, result, err)
	}
}

func (h *Handler) serveMusterStatus(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.MusterStatus(q.ctx, h.Home)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveFlags(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.Flags(q.ctx)
	h.respond(w, 200, result, err)
}

var serveFlagWrite = withBody(contract.ValidateFlag, func(h *Handler, q *requestState, request contract.Flag) (any, error) {
	return h.App.RaiseFlag(q.ctx, request)
})

var serveFlagClear = withBody(contract.ValidateFlagKey, func(h *Handler, q *requestState, request contract.FlagKey) (any, error) {
	return h.App.ClearFlag(q.ctx, request)
})

func (h *Handler) serveScoutStatus(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.ScoutStatus(q.ctx)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveScoutImports(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.ScoutImports(q.ctx)
	h.respond(w, 200, result, err)
}

var serveScoutSettings = withBody(contract.ValidateScoutSettings,
	func(h *Handler, q *requestState, request contract.ScoutSettings) (any, error) {
		request.Actor = q.actor
		return h.App.ConfigureScout(q.ctx, request)
	})

var serveScoutClaim = withBody(contract.ValidateScoutClaim,
	func(h *Handler, q *requestState, request contract.ScoutClaim) (any, error) {
		return h.App.ClaimScout(q.ctx, request)
	})

func serveScoutPage(h *Handler, w http.ResponseWriter, r *http.Request, q *requestState) {
	request, issues := contract.ValidateScoutPage(q.input, q.keys)
	request.ClaimNext = r.URL.Query().Get("claim_next") == "true"
	h.respondValid(w, q, issues, func() (any, error) {
		return h.App.ScoutPage(q.ctx, q.route.passID, request)
	})
}

var serveScoutCandidates = withBody(contract.ValidateScoutCandidates,
	func(h *Handler, q *requestState, request contract.ScoutCandidates) (any, error) {
		return h.App.ScoutCandidates(q.ctx, q.route.passID, request)
	})

var serveScoutFailure = withBody(contract.ValidateScoutFailure,
	func(h *Handler, q *requestState, request contract.ScoutFailure) (any, error) {
		return h.App.ScoutFailure(q.ctx, q.route.passID, request)
	})

var serveScoutDecision = withBody(contract.ValidateScoutDecision,
	func(h *Handler, q *requestState, request contract.ScoutDecision) (any, error) {
		return h.App.ScoutDecision(q.ctx, q.route.repositoryID, q.pathNumber, request)
	})

func (h *Handler) serveWriterUsage(w http.ResponseWriter, r *http.Request, q *requestState) {
	request, issues := contract.ValidateUsageSnapshot(q.input, q.keys, h.App.Clock())
	h.respondValid(w, q, issues, func() (any, error) { return h.App.OwnUsage(q.ctx, q.writerID, request) })
}

func (h *Handler) serveCaptainUsage(w http.ResponseWriter, r *http.Request, q *requestState) {
	request, issues := contract.ValidateCaptainUsage(q.input, q.keys, h.App.Clock())
	h.respondValid(w, q, issues, func() (any, error) {
		return h.App.CaptainUsage(q.ctx, q.route.itemID, q.route.executionID, q.route.writerID, request)
	})
}

func (h *Handler) serveCaptainQuota(w http.ResponseWriter, r *http.Request, q *requestState) {
	request, issues := contract.ValidateCaptainQuota(q.input, q.keys, h.App.Clock())
	h.respondValid(w, q, issues, func() (any, error) { return h.App.CaptainQuota(q.ctx, q.route.captainID, request) })
}

var serveGithubObservation = withBody(contract.ValidateObservation,
	func(h *Handler, q *requestState, request contract.Observation) (any, error) {
		return h.App.RecordObservation(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveQuarantineSoak = withBody(contract.ValidateSoakObservation,
	func(h *Handler, q *requestState, request contract.SoakObservation) (any, error) {
		return h.App.RecordSoak(q.ctx, q.route.itemID, q.route.executionID, request)
	})

func (h *Handler) serveIssueClosures(w http.ResponseWriter, r *http.Request, q *requestState) {
	after := r.URL.Query().Get("after")
	var issues []contract.Issue
	if after != "" && len(contract.ValidateIdentifier(after, "after")) != 0 {
		issues = []contract.Issue{{Loc: []any{"query", "after"}, Msg: "Invalid execution cursor"}}
	}
	h.respondValid(w, q, issues, func() (any, error) {
		return h.App.IssueClosures(q.ctx, q.route.repositoryID, after)
	})
}

func (h *Handler) serveIssueClosureDiscovery(w http.ResponseWriter, r *http.Request, q *requestState) {
	repositories := r.URL.Query()["repository_id"]
	var issues []contract.Issue
	if len(repositories) == 0 || len(repositories) > 10 {
		issues = append(issues, contract.Issue{Loc: []any{"query", "repository_id"}, Msg: "Expected 1 to 10 repository IDs"})
	} else {
		seen := make(map[string]bool, len(repositories))
		for index, id := range repositories {
			if len(contract.ValidateIdentifier(id, "repository_id")) != 0 || seen[id] {
				issues = append(issues, contract.Issue{Loc: []any{"query", "repository_id", index}, Msg: "Expected a valid, unique repository ID"})
			}
			seen[id] = true
		}
	}
	h.respondValid(w, q, issues, func() (any, error) {
		return h.App.IssueClosureDiscovery(q.ctx, repositories)
	})
}

var serveIssueClosure = withBody(contract.ValidateIssueClosure,
	func(h *Handler, q *requestState, request contract.IssueClosure) (any, error) {
		return h.App.IssueClosure(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveLocalChecks = withBody(contract.ValidateLocalChecks,
	func(h *Handler, q *requestState, request contract.LocalChecks) (any, error) {
		return h.App.RecordLocalChecks(q.ctx, q.route.itemID, q.route.executionID, request)
	})

func (h *Handler) serveReconcilerHeartbeat(w http.ResponseWriter, r *http.Request, q *requestState) {
	var request *contract.ReconcilerHeartbeat
	var issues []contract.Issue
	if q.input != nil {
		var body contract.ReconcilerHeartbeat
		body, issues = contract.ValidateReconcilerHeartbeat(q.input, q.keys)
		request = &body
	}
	h.respondValid(w, q, issues, func() (any, error) { return h.App.ReconcilerHeartbeat(q.ctx, q.route.runnerID, request) })
}

func (h *Handler) serveReconcilerRetire(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.RetireReconciler(q.ctx, q.route.runnerID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveArchiveRead(w http.ResponseWriter, r *http.Request, q *requestState) {
	sessionID, issues := contract.ValidateArchiveQuery(r.URL.Query())
	if len(issues) > 0 {
		writeValidationError(w, issues)
		return
	}
	result, err := h.App.ArchiveStatus(q.ctx, sessionID)
	h.respond(w, 200, result, err)
}

var serveArchiveWrite = withBody(contract.ValidateArchive,
	func(h *Handler, q *requestState, request contract.SessionArchive) (any, error) {
		return h.App.RecordArchive(q.ctx, request)
	})

var serveReply = withBody(contract.ValidateReply, func(h *Handler, q *requestState, request contract.Reply) (any, error) {
	request.Actor = q.actor
	if q.role == "intake" && request.AnsweredBy != "owner" {
		return nil, &application.Forbidden{Message: "Intake replies answer as the owner"}
	}
	return h.App.Reply(q.ctx, q.route.itemID, q.route.executionID, request, *q.key)
})

var serveSteer = withBody(contract.ValidateSteering, func(h *Handler, q *requestState, request contract.Steering) (any, error) {
	request.Actor = q.actor
	return h.App.Steer(q.ctx, q.route.itemID, q.route.executionID, request, q.key)
})

var serveRerun = withBody(contract.ValidateRerun, func(h *Handler, q *requestState, request contract.Rerun) (any, error) {
	request.Actor = q.actor
	return h.App.Rerun(q.ctx, q.route.itemID, q.route.executionID, request, q.key)
})

func (h *Handler) serveRole(w http.ResponseWriter, r *http.Request, q *requestState) {
	writeJSON(w, 200, map[string]any{"role": q.role})
}

func (h *Handler) serveRepositories(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.Repositories(q.ctx)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveDispatch(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.DispatchSettings(q.ctx)
	h.respond(w, 200, result, err)
}

var serveSetDispatch = withBody(contract.ValidateDispatchUpdate,
	func(h *Handler, q *requestState, request contract.DispatchUpdate) (any, error) {
		return h.App.SetDispatch(q.ctx, request)
	})

func (h *Handler) serveInbox(w http.ResponseWriter, r *http.Request, q *requestState) {
	query, issues := contract.ValidateInboxQuery(r.URL.Query())
	if len(issues) > 0 {
		writeValidationError(w, issues)
		return
	}
	result, err := h.App.Inbox(q.ctx, query)
	h.respond(w, 200, result, err)
}

var serveRegister = withBody(contract.ValidateRegistration,
	func(h *Handler, q *requestState, request contract.Registration) (any, error) {
		return h.App.Register(q.ctx, request)
	})

func (h *Handler) serveInspect(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.Inspect(q.ctx, q.route.itemID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveTitle(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.DisplayTitle(q.ctx, q.route.itemID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveHistory(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.History(q.ctx, q.route.itemID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveTimeline(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.Timeline(q.ctx, q.route.itemID, q.route.executionID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveDraft(w http.ResponseWriter, r *http.Request, q *requestState) {
	markdown, err := h.App.Draft(q.ctx, q.route.itemID, q.route.executionID, q.route.revision)
	h.writeMarkdown(w, markdown, err)
}

func (h *Handler) serveReport(w http.ResponseWriter, r *http.Request, q *requestState) {
	markdown, err := h.App.Report(q.ctx, q.route.itemID, q.route.executionID)
	h.writeMarkdown(w, markdown, err)
}

func (h *Handler) writeMarkdown(w http.ResponseWriter, markdown string, err error) {
	if err != nil {
		h.failure(w, err)
		return
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.WriteHeader(200)
	w.Write([]byte(markdown))
}

var serveSetTitle = withBody(contract.ValidateDisplayTitle,
	func(h *Handler, q *requestState, request contract.DisplayTitle) (any, error) {
		return h.App.SetDisplayTitle(q.ctx, q.route.itemID, request, *q.key)
	})

var serveRetryFinalization = withBody(contract.ValidateVersioned,
	func(h *Handler, q *requestState, request contract.Versioned) (any, error) {
		return h.App.RetryFinalization(q.ctx, q.route.itemID, q.route.executionID, request, q.actor, q.key)
	})

func stopRequest(event application.Event) routeHandler {
	return withBody(contract.ValidateCancellation, func(h *Handler, q *requestState, request contract.Cancellation) (any, error) {
		return h.App.RequestStop(q.ctx, q.route.itemID, q.route.executionID, request, event, q.key)
	})
}

var serveIntake = withBody(contract.ValidateIntake, func(h *Handler, q *requestState, request contract.Intake) (any, error) {
	request.Actor = q.actor
	if h.dispatch != nil {
		h.dispatch()
	}
	return h.App.Intake(q.ctx, request, q.key)
})

func (h *Handler) serveWriterAttempt(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.WriterNext(q.ctx, q.writerID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveWriterCurrent(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.CurrentWriter(q.ctx, q.writerID)
	h.respond(w, 200, result, err)
}

var serveWriterProgress = withBody(contract.ValidateWriterProgress,
	func(h *Handler, q *requestState, request contract.WriterProgress) (any, error) {
		return h.App.WriterProgress(q.ctx, q.writerID, request)
	})

var serveWriterCapacity = withBody(contract.ValidateWriterCapacity,
	func(h *Handler, q *requestState, request contract.WriterCapacity) (any, error) {
		return h.App.WriterCapacity(q.ctx, q.writerID, request)
	})

var serveWriterReview = withBody(contract.ValidateWriterReview,
	func(h *Handler, q *requestState, request contract.WriterReview) (any, error) {
		return h.App.WriterReview(q.ctx, q.writerID, request)
	})

var serveWriterPreMerge = withBody(contract.ValidateWriterPreMerge,
	func(h *Handler, q *requestState, request contract.WriterPreMerge) (any, error) {
		return h.App.WriterPreMerge(q.ctx, q.writerID, request)
	})

var serveWriterMergeRequest = withBody(contract.ValidateMergeRequest,
	func(h *Handler, q *requestState, request contract.ReviewHead) (any, error) {
		return h.App.WriterMergeRequest(q.ctx, q.writerID, request)
	})

func (h *Handler) serveMergeAuthorizations(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.MergeAuthorizations(q.ctx)
	h.respond(w, 200, result, err)
}

var serveMergeAuthorize = withBody(contract.ValidateMergeAuthorization,
	func(h *Handler, q *requestState, request contract.MergeAuthorization) (any, error) {
		return h.App.AuthorizeMerge(q.ctx, request, q.actor)
	})

var serveMergeWithdraw = withBody(contract.ValidateMergeWithdrawal,
	func(h *Handler, q *requestState, request contract.MergeWithdrawal) (any, error) {
		return h.App.WithdrawMergeAuthorization(q.ctx, request, q.actor)
	})

var serveHostMerge = withBody(contract.ValidateHostMerge,
	func(h *Handler, q *requestState, request contract.HostMerge) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.HostMerge(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveWriterRegister = withBody(contract.ValidateWriterRegistration,
	func(h *Handler, q *requestState, request contract.WriterRegistration) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.RegisterWriter(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveWriterUpdate = withBody(contract.ValidateWriterUpdate,
	func(h *Handler, q *requestState, request contract.WriterUpdate) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.UpdateWriter(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveWriterWithdraw = withBody(contract.ValidateWriterWithdrawal,
	func(h *Handler, q *requestState, request contract.WriterWithdrawal) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.WithdrawWriter(q.ctx, q.route.itemID, q.route.executionID, request)
	})

var serveWriterResult = withBody(contract.ValidateWriterResult,
	func(h *Handler, q *requestState, request contract.WriterResult) (any, error) {
		return h.App.WriterResult(q.ctx, q.route.itemID, q.route.executionID, q.writerID, request, q.key)
	})

var serveWriterStop = withBody(contract.ValidateAttemptEvent,
	func(h *Handler, q *requestState, request contract.AttemptEvent) (any, error) {
		return h.App.WriterStopConfirmed(q.ctx, q.route.itemID, q.route.executionID, q.writerID, request, q.key)
	})

func (h *Handler) serveCaptains(w http.ResponseWriter, r *http.Request, q *requestState) {
	limit, summary, issues := contract.ValidateCaptainList(r.URL.RawQuery)
	if issues = append(q.pathIssues, issues...); len(issues) > 0 {
		writeValidationError(w, issues)
		return
	}
	h.serveConditional(w, r, func(c application.ConditionalRead) (application.OperatorResponse, error) {
		return h.App.CaptainList(q.ctx, limit, summary, c)
	})
}

func (h *Handler) serveCaptain(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.Captain(q.ctx, q.route.captainID)
	h.respond(w, 200, result, err)
}

func (h *Handler) serveCaptainBriefing(w http.ResponseWriter, r *http.Request, q *requestState) {
	result, err := h.App.CaptainBriefing(q.ctx, q.route.captainID)
	h.respond(w, 200, result, err)
}

var serveCaptainBriefingPrepare = withBody(contract.ValidateCaptainBriefing,
	func(h *Handler, q *requestState, request contract.CaptainBriefingRequest) (any, error) {
		return h.App.PrepareCaptainBriefing(q.ctx, q.route.captainID, request)
	})

var serveCaptainBriefingAck = withBody(contract.ValidateCaptainBriefingAck,
	func(h *Handler, q *requestState, request contract.CaptainBriefingAck) (any, error) {
		return h.App.AcknowledgeCaptainBriefing(q.ctx, q.route.captainID, request)
	})

func (h *Handler) serveCaptainCurrent(w http.ResponseWriter, r *http.Request, q *requestState) {
	ref, issues := contract.ValidateCaptainCurrentQuery(r.URL.RawQuery)
	h.respondValid(w, q, issues, func() (any, error) { return h.App.CurrentCaptain(q.ctx, ref) })
}

var serveCaptainRegister = withBody(contract.ValidateCaptainRegistration,
	func(h *Handler, q *requestState, request contract.CaptainRegistration) (any, error) {
		return h.App.RegisterCaptain(q.ctx, request, q.key)
	})

var serveCaptainHeartbeat = withBody(contract.ValidateCaptainHeartbeat,
	func(h *Handler, q *requestState, request contract.CaptainHeartbeat) (any, error) {
		return h.App.CaptainHeartbeat(q.ctx, q.route.captainID, request)
	})

var serveCaptainReinforce = withBody(contract.ValidateReinforcement,
	func(h *Handler, q *requestState, request contract.Reinforcement) (any, error) {
		return h.App.CaptainReinforcement(q.ctx, q.route.captainID, request)
	})

var serveCaptainRemove = withBody(contract.ValidateCaptainRemoval,
	func(h *Handler, q *requestState, request contract.CaptainRemoval) (any, error) {
		return h.App.RemoveCaptain(q.ctx, q.route.captainID, request)
	})

var serveCaptainRetire = withBody(contract.ValidateCaptainRetirement,
	func(h *Handler, q *requestState, request contract.CaptainRetirement) (any, error) {
		if request.CaptainID != nil {
			q.captainActor = *request.CaptainID
		}
		return h.App.RetireCaptain(q.ctx, q.route.captainID, request, q.role == "owner")
	})

// serveHandoff refuses Captain-attributed requests even with the owner token: a Captain can't grant itself work.
func serveHandoff(h *Handler, w http.ResponseWriter, r *http.Request, q *requestState) {
	if r.Header.Get("X-Phalanx-Captain-ID") != "" || r.Header.Get("X-Phalanx-Captain-Session") != "" {
		writeJSON(w, 403, map[string]any{"detail": "Only the owner hands work off; a Captain session cannot"})
		return
	}
	request, issues := contract.ValidateHandoff(q.input, q.keys)
	h.respondValid(w, q, issues, func() (any, error) {
		return h.App.Handoff(q.ctx, request, q.actor, q.key)
	})
}

var serveCaptainAction = withBody(contract.ValidateCaptainAction,
	func(h *Handler, q *requestState, request contract.CaptainAction) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.CaptainAction(q.ctx, q.route.itemID, request, q.key)
	})

var serveWorkHold = withBody(contract.ValidateWorkHold,
	func(h *Handler, q *requestState, request contract.WorkHold) (any, error) {
		q.captainActor = request.CaptainID
		return h.App.WorkHold(q.ctx, q.route.itemID, q.route.executionID, request, q.key)
	})

var serveFlagReview = withBody(contract.ValidateFlagReview,
	func(h *Handler, q *requestState, request contract.FlagReview) (any, error) {
		if request.CaptainID != nil {
			q.captainActor = *request.CaptainID
		} else if q.role != "owner" {
			return nil, &application.Forbidden{Message: "A runner reviews a flag as an acting Captain"}
		}
		return h.App.ReviewMergeFlag(q.ctx, q.route.itemID, q.route.executionID, request, q.actor, q.key)
	})

var serveExternalDelivery = withBody(contract.ValidateExternalDelivery,
	func(h *Handler, q *requestState, request contract.ExternalDelivery) (any, error) {
		if request.CaptainID != nil {
			q.captainActor = *request.CaptainID
		} else if q.role != "owner" {
			return nil, &application.Forbidden{Message: "A runner records external delivery as an acting Captain"}
		}
		return h.App.RecordExternalDelivery(q.ctx, q.route.itemID, q.route.executionID, request, q.actor, q.key)
	})
