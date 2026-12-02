package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
)

type operation uint8

const (
	opUnknown operation = iota
	opArchiveRead
	opArchiveWrite
	opCancel
	opCaptain
	opCaptainAction
	opCaptainCurrent
	opCaptainHeartbeat
	opCaptainRegister
	opCaptainRemove
	opCaptainReinforce
	opCaptainUsage
	opCaptains
	opCloseFailure
	opDispatch
	opDocumentation
	opDraft
	opFlagClear
	opFlagWrite
	opFlags
	opGithubObservation
	opHealth
	opHistory
	opInbox
	opInspect
	opIntake
	opLocalChecks
	opMusterStatus
	opOperatorAsset
	opOperatorGroup
	opOperatorItem
	opOperatorList
	opOperatorOverview
	opOperatorShell
	opOperatorTimeline
	opOwner
	opReconcilerHeartbeat
	opReconcilerRetire
	opRegister
	opReply
	opReport
	opRepositories
	opRerun
	opRetryFinalization
	opRunner
	opScoutClaim
	opScoutDecision
	opScoutFailure
	opScoutPage
	opScoutSettings
	opScoutStatus
	opSetDispatch
	opSetTitle
	opSteer
	opTimeline
	opTitle
	opWriterAttempt
	opWriterCapacity
	opWriterCurrent
	opWriterProgress
	opWriterRegister
	opWriterResult
	opWriterStop
	opWriterUpdate
	opWriterUsage
	opWriterWithdraw
)

type routeHandler func(*Handler, http.ResponseWriter, *http.Request, *requestState)

type routeSpec struct {
	pattern   string
	method    string
	operation operation
	policy    accessPolicy
	origin    originRule
	body      bool
	serve     routeHandler
}

type route struct {
	*routeSpec
	itemID, executionID, captainID, runnerID, writerID, passID string
	repositoryID, number, label, revision                      string
}

type requestState struct {
	ctx            context.Context
	route          route
	input          any
	keys           []string
	key            *string
	bodyPresent    bool
	role, writerID string
	pathIssues     []contract.Issue
	pathNumber     json.Number
}

// Ordering selects the path fallback and the order of methods in Allow.
var routes = []routeSpec{
	{"/health", "GET", opHealth, public, noOrigin, false, (*Handler).serveHealth},
	{"/v1/owner/status", "GET", opOwner, ownerOnly, noOrigin, false, (*Handler).serveRole},
	{"/v1/runner/status", "GET", opRunner, runnerOnly, noOrigin, false, (*Handler).serveRole},
	{"/v1/owner/inbox", "GET", opInbox, ownerOnly, noOrigin, false, (*Handler).serveInbox},
	{"/v1/writer/attempt", "POST", opWriterAttempt, writerOnly, noOrigin, false, (*Handler).serveWriter},
	{"/v1/writer", "GET", opWriterCurrent, writerOnly, noOrigin, false, (*Handler).serveWriterCurrent},
	{"/v1/writer/progress", "POST", opWriterProgress, writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/writer/capacity", "POST", opWriterCapacity, writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/writer/usage", "POST", opWriterUsage, writerOnly, noOrigin, true, (*Handler).serveUsage},
	{"/v1/issue-scout", "GET", opScoutStatus, boardReader, noOrigin, false, (*Handler).serveScout},
	{"/v1/issue-scout/settings", "PUT", opScoutSettings, ownerOnly, browserOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/claim", "POST", opScoutClaim, ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/flags", "PUT", opFlagWrite, ownerRunner, noOrigin, true, (*Handler).serveFlagMutation},
	{"/v1/flags", "GET", opFlags, boardReader, noOrigin, false, (*Handler).serveFlags},
	{"/v1/flags/clear", "POST", opFlagClear, ownerRunner, noOrigin, true, (*Handler).serveFlagMutation},
	{"/v1/operator/executions", "GET", opOperatorList, boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/overview", "GET", opOperatorOverview, boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/muster/status", "GET", opMusterStatus, ownerRunner, noOrigin, false, (*Handler).serveMusterStatus},
	{"/operator/api/repositories", "GET", opRepositories, boardOwner, localOrigin, false, (*Handler).serveRepositories},
	{"/operator/api/items", "POST", opIntake, boardOwner, browserAndLocalOrigin, true, (*Handler).serveIntake},
	{"/operator/api/dispatch/settings", "GET", opDispatch, boardOwner, localOrigin, false, (*Handler).serveDispatch},
	{"/operator/api/dispatch/settings", "PUT", opSetDispatch, boardOwner, browserAndLocalOrigin, true, (*Handler).serveSetDispatch},
	{"/operator/", "GET", opOperatorShell, public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/queue", "GET", opOperatorShell, public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/history", "GET", opOperatorShell, public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/openapi.json", "GET", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/openapi.json", "HEAD", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs", "GET", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs", "HEAD", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "GET", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "HEAD", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/redoc", "GET", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/redoc", "HEAD", opDocumentation, public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/v1/dispatch/settings", "GET", opDispatch, boardReader, noOrigin, false, (*Handler).serveDispatch},
	{"/v1/dispatch/settings", "PUT", opSetDispatch, ownerOnly, browserOrigin, true, (*Handler).serveSetDispatch},
	{"/v1/captains", "GET", opCaptains, boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/captains", "POST", opCaptainRegister, ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/current", "GET", opCaptainCurrent, boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/session-archives", "GET", opArchiveRead, ownerRunner, noOrigin, false, (*Handler).serveArchiveRead},
	{"/v1/session-archives", "PUT", opArchiveWrite, ownerRunner, noOrigin, true, (*Handler).serveArchiveWrite},
	{"/v1/repositories", "GET", opRepositories, authenticated, noOrigin, false, (*Handler).serveRepositories},
	{"/v1/repositories", "POST", opRegister, ownerOnly, noOrigin, true, (*Handler).serveRegister},
	{"/v1/items", "POST", opIntake, ownerOnly, browserOrigin, true, (*Handler).serveIntake},
	{"/operator/assets/{asset...}", "GET", opOperatorAsset, public, noOrigin, false, (*Handler).serveOperatorAsset},
	{"/operator/assets/{asset...}", "HEAD", opOperatorAsset, public, noOrigin, false, (*Handler).serveOperatorAsset},
	{"/operator/items/{itemID}", "GET", opOperatorShell, public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/executions/{executionID}", "GET", opOperatorShell, public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/api/issue-scout/{repositoryID}/{number}/decision", "POST", opScoutDecision, boardOwner, browserAndLocalOrigin, true, (*Handler).serveScout},
	{"/operator/api/issue-scout/settings", "PUT", opScoutSettings, boardOwner, browserAndLocalOrigin, true, (*Handler).serveScout},
	{"/v1/operator/items/{itemID}", "GET", opOperatorItem, boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/groups/{label}", "GET", opOperatorGroup, boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/executions/{executionID}/timeline", "GET", opOperatorTimeline, boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/issue-scout/passes/{passID}/page", "POST", opScoutPage, ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/passes/{passID}/failure", "POST", opScoutFailure, ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/issues/{repositoryID}/{number}/decision", "POST", opScoutDecision, ownerOnly, browserOrigin, true, (*Handler).serveScout},
	{"/v1/items/{itemID}", "GET", opInspect, authenticated, noOrigin, false, (*Handler).serveInspect},
	{"/v1/items/{itemID}/title", "GET", opTitle, ownerOnly, noOrigin, false, (*Handler).serveTitle},
	{"/v1/items/{itemID}/title", "PUT", opSetTitle, ownerOnly, browserOrigin, true, (*Handler).serveSetTitle},
	{"/v1/items/{itemID}/executions", "GET", opHistory, authenticated, noOrigin, false, (*Handler).serveHistory},
	{"/v1/items/{itemID}/captain-actions", "POST", opCaptainAction, ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/items/{itemID}/executions/{executionID}", "PATCH", opSteer, ownerOnly, noOrigin, true, (*Handler).serveSteering},
	{"/v1/items/{itemID}/executions/{executionID}/timeline", "GET", opTimeline, authenticated, noOrigin, false, (*Handler).serveTimeline},
	{"/v1/items/{itemID}/executions/{executionID}/report", "GET", opReport, boardReader, noOrigin, false, (*Handler).serveReport},
	{"/v1/items/{itemID}/executions/{executionID}/github-observation", "POST", opGithubObservation, runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/items/{itemID}/executions/{executionID}/local-checks", "POST", opLocalChecks, runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/items/{itemID}/executions/{executionID}/cancel", "POST", opCancel, ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/close-failure", "POST", opCloseFailure, ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/retry-finalization", "POST", opRetryFinalization, ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "POST", opWriterRegister, ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "PATCH", opWriterUpdate, ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/result", "POST", opWriterResult, writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/stop-confirmed", "POST", opWriterStop, writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/reply", "POST", opReply, ownerOnly, noOrigin, true, (*Handler).serveReply},
	{"/v1/items/{itemID}/executions/{executionID}/rerun", "POST", opRerun, ownerOnly, noOrigin, true, (*Handler).serveSteering},
	{"/v1/items/{itemID}/executions/{executionID}/writer/withdraw", "POST", opWriterWithdraw, ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/drafts/{revision}", "GET", opDraft, authenticated, noOrigin, false, (*Handler).serveDraft},
	{"/v1/items/{itemID}/executions/{executionID}/writers/{writerID}/usage", "POST", opCaptainUsage, ownerRunner, noOrigin, true, (*Handler).serveUsage},
	{"/v1/reconcilers/{runnerID}", "DELETE", opReconcilerRetire, ownerRunner, noOrigin, false, (*Handler).serveReconciliation},
	{"/v1/reconcilers/{runnerID}/heartbeat", "POST", opReconcilerHeartbeat, runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/captains/{captainID}", "GET", opCaptain, boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}", "PUT", opCaptainHeartbeat, ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}/reinforcement", "PUT", opCaptainReinforce, ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}/remove", "POST", opCaptainRemove, ownerOnly, browserOrigin, true, (*Handler).serveCaptains},
}

func match(path, method string) (route, string) {
	var fallback route
	var methods []string
	for i := range routes {
		spec := &routes[i]
		// Once a path matches, only its other method variants participate.
		if fallback.routeSpec != nil && spec.pattern != fallback.pattern {
			continue
		}
		target, ok := matchPattern(spec, path)
		if !ok {
			continue
		}
		if fallback.routeSpec == nil {
			fallback = target
		}
		methods = append(methods, spec.method)
		if spec.method == method {
			return target, ""
		}
	}
	if fallback.routeSpec != nil {
		return fallback, strings.Join(methods, ", ")
	}
	return route{}, ""
}

func matchPattern(spec *routeSpec, path string) (route, bool) {
	target := route{routeSpec: spec}
	if !strings.Contains(spec.pattern, "{") {
		return target, path == spec.pattern
	}
	if strings.HasSuffix(spec.pattern, "{asset...}") {
		return target, strings.HasPrefix(path, strings.TrimSuffix(spec.pattern, "{asset...}"))
	}
	pattern, parts := strings.Split(spec.pattern, "/"), strings.Split(path, "/")
	if len(pattern) != len(parts) {
		return route{}, false
	}
	for i, segment := range pattern {
		if !strings.HasPrefix(segment, "{") {
			if segment != parts[i] {
				return route{}, false
			}
			continue
		}
		if parts[i] == "" {
			return route{}, false
		}
		switch segment {
		case "{itemID}":
			target.itemID = parts[i]
		case "{executionID}":
			target.executionID = parts[i]
		case "{captainID}":
			target.captainID = parts[i]
		case "{runnerID}":
			target.runnerID = parts[i]
		case "{writerID}":
			target.writerID = parts[i]
		case "{passID}":
			target.passID = parts[i]
		case "{repositoryID}":
			target.repositoryID = parts[i]
		case "{number}":
			target.number = parts[i]
		case "{label}":
			target.label = parts[i]
		case "{revision}":
			target.revision = parts[i]
		}
	}
	return target, true
}
