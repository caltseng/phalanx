package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
)

type routeHandler func(*Handler, http.ResponseWriter, *http.Request, *requestState)

type routeSpec struct {
	pattern string
	method  string
	name    string
	policy  accessPolicy
	origin  originRule
	body    bool
	serve   routeHandler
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
	actor          string // authenticated principal: "google:<email>" for sessions, else the role
	session        bool   // owner role from a Google browser session cookie
	publicOrigin   string // operator-configured public origin also accepted as same-origin
	pathIssues     []contract.Issue
	pathNumber     json.Number
}

// Ordering selects the path fallback and the order of methods in Allow.
var routes = []routeSpec{
	{"/", "GET", "landing", public, noOrigin, false, (*Handler).serveLanding},
	{"/", "HEAD", "landing", public, noOrigin, false, (*Handler).serveLanding},
	{"/health", "GET", "health", public, noOrigin, false, (*Handler).serveHealth},
	{"/v1/owner/status", "GET", "owner", ownerOnly, noOrigin, false, (*Handler).serveRole},
	{"/v1/runner/status", "GET", "runner", runnerOnly, noOrigin, false, (*Handler).serveRole},
	{"/v1/owner/inbox", "GET", "inbox", ownerOnly, noOrigin, false, (*Handler).serveInbox},
	{"/v1/writer/attempt", "POST", "writerAttempt", writerOnly, noOrigin, false, (*Handler).serveWriter},
	{"/v1/writer", "GET", "writerCurrent", writerOnly, noOrigin, false, (*Handler).serveWriterCurrent},
	{"/v1/writer/progress", "POST", "writerProgress", writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/writer/capacity", "POST", "writerCapacity", writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/writer/usage", "POST", "writerUsage", writerOnly, noOrigin, true, (*Handler).serveUsage},
	{"/v1/issue-scout", "GET", "scoutStatus", boardReader, noOrigin, false, (*Handler).serveScout},
	{"/v1/issue-scout/settings", "PUT", "scoutSettings", ownerOnly, browserOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/claim", "POST", "scoutClaim", ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/flags", "PUT", "flagWrite", ownerRunner, noOrigin, true, (*Handler).serveFlagMutation},
	{"/v1/flags", "GET", "flags", boardReader, noOrigin, false, (*Handler).serveFlags},
	{"/v1/flags/clear", "POST", "flagClear", ownerRunner, noOrigin, true, (*Handler).serveFlagMutation},
	{"/v1/operator/executions", "GET", "operatorList", boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/overview", "GET", "operatorOverview", boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/muster/status", "GET", "musterStatus", ownerRunner, noOrigin, false, (*Handler).serveMusterStatus},
	{"/operator/api/repositories", "GET", "repositories", boardOwner, localOrigin, false, (*Handler).serveRepositories},
	{"/operator/api/items", "POST", "intake", boardOwner, browserAndLocalOrigin, true, (*Handler).serveIntake},
	{"/operator/api/dispatch/settings", "GET", "dispatch", boardOwner, localOrigin, false, (*Handler).serveDispatch},
	{"/operator/api/dispatch/settings", "PUT", "setDispatch", boardOwner, browserAndLocalOrigin, true, (*Handler).serveSetDispatch},
	{"/operator/", "GET", "operatorShell", public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/queue", "GET", "operatorShell", public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/history", "GET", "operatorShell", public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/auth/session", "GET", "signInState", public, noOrigin, false, (*Handler).serveSignInState},
	{"/operator/auth/google/start", "GET", "googleStart", public, noOrigin, false, (*Handler).serveGoogleStart},
	{"/operator/auth/google/callback", "GET", "googleCallback", public, noOrigin, false, (*Handler).serveGoogleCallback},
	{"/operator/auth/signout", "POST", "signOut", public, noOrigin, false, (*Handler).serveSignOut},
	{"/openapi.json", "GET", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/openapi.json", "HEAD", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs", "GET", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs", "HEAD", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "GET", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "HEAD", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/redoc", "GET", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/redoc", "HEAD", "documentation", public, noOrigin, false, (*Handler).serveDocumentationRoute},
	{"/v1/dispatch/settings", "GET", "dispatch", boardReader, noOrigin, false, (*Handler).serveDispatch},
	{"/v1/dispatch/settings", "PUT", "setDispatch", ownerOnly, browserOrigin, true, (*Handler).serveSetDispatch},
	{"/v1/captains", "GET", "captains", boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/captains", "POST", "captainRegister", ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/current", "GET", "captainCurrent", boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/session-archives", "GET", "archiveRead", ownerRunner, noOrigin, false, (*Handler).serveArchiveRead},
	{"/v1/session-archives", "PUT", "archiveWrite", ownerRunner, noOrigin, true, (*Handler).serveArchiveWrite},
	{"/v1/repositories", "GET", "repositories", authenticated, noOrigin, false, (*Handler).serveRepositories},
	{"/v1/repositories", "POST", "register", ownerOnly, noOrigin, true, (*Handler).serveRegister},
	{"/v1/items", "POST", "intake", ownerOnly, browserOrigin, true, (*Handler).serveIntake},
	{"/operator/assets/{asset...}", "GET", "operatorAsset", public, noOrigin, false, (*Handler).serveOperatorAsset},
	{"/operator/assets/{asset...}", "HEAD", "operatorAsset", public, noOrigin, false, (*Handler).serveOperatorAsset},
	{"/operator/items/{itemID}", "GET", "operatorShell", public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/executions/{executionID}", "GET", "operatorShell", public, noOrigin, false, (*Handler).serveOperatorShell},
	{"/operator/api/issue-scout/{repositoryID}/{number}/decision", "POST", "scoutDecision", boardOwner, browserAndLocalOrigin, true, (*Handler).serveScout},
	{"/operator/api/issue-scout/settings", "PUT", "scoutSettings", boardOwner, browserAndLocalOrigin, true, (*Handler).serveScout},
	{"/v1/operator/items/{itemID}", "GET", "operatorItem", boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/groups/{label}", "GET", "operatorGroup", boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/operator/executions/{executionID}/timeline", "GET", "operatorTimeline", boardReader, noOrigin, false, (*Handler).serveOperatorRead},
	{"/v1/issue-scout/passes/{passID}/page", "POST", "scoutPage", ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/passes/{passID}/failure", "POST", "scoutFailure", ownerRunner, noOrigin, true, (*Handler).serveScout},
	{"/v1/issue-scout/issues/{repositoryID}/{number}/decision", "POST", "scoutDecision", ownerOnly, browserOrigin, true, (*Handler).serveScout},
	{"/v1/items/{itemID}", "GET", "inspect", authenticated, noOrigin, false, (*Handler).serveInspect},
	{"/v1/items/{itemID}/title", "GET", "title", ownerOnly, noOrigin, false, (*Handler).serveTitle},
	{"/v1/items/{itemID}/title", "PUT", "setTitle", ownerOnly, browserOrigin, true, (*Handler).serveSetTitle},
	{"/v1/items/{itemID}/executions", "GET", "history", authenticated, noOrigin, false, (*Handler).serveHistory},
	{"/v1/items/{itemID}/captain-actions", "POST", "captainAction", ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/items/{itemID}/executions/{executionID}", "PATCH", "steer", ownerOnly, noOrigin, true, (*Handler).serveSteering},
	{"/v1/items/{itemID}/executions/{executionID}/timeline", "GET", "timeline", authenticated, noOrigin, false, (*Handler).serveTimeline},
	{"/v1/items/{itemID}/executions/{executionID}/report", "GET", "report", boardReader, noOrigin, false, (*Handler).serveReport},
	{"/v1/items/{itemID}/executions/{executionID}/github-observation", "POST", "githubObservation", runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/items/{itemID}/executions/{executionID}/local-checks", "POST", "localChecks", runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/items/{itemID}/executions/{executionID}/cancel", "POST", "cancel", ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/close-failure", "POST", "closeFailure", ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/retry-finalization", "POST", "retryFinalization", ownerOnly, noOrigin, true, (*Handler).serveStopRequest},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "POST", "writerRegister", ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "PATCH", "writerUpdate", ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/result", "POST", "writerResult", writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/stop-confirmed", "POST", "writerStop", writerOnly, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/reply", "POST", "reply", ownerOnly, noOrigin, true, (*Handler).serveReply},
	{"/v1/items/{itemID}/executions/{executionID}/rerun", "POST", "rerun", ownerOnly, noOrigin, true, (*Handler).serveSteering},
	{"/v1/items/{itemID}/executions/{executionID}/writer/withdraw", "POST", "writerWithdraw", ownerRunner, noOrigin, true, (*Handler).serveWriter},
	{"/v1/items/{itemID}/executions/{executionID}/drafts/{revision}", "GET", "draft", authenticated, noOrigin, false, (*Handler).serveDraft},
	{"/v1/items/{itemID}/executions/{executionID}/writers/{writerID}/usage", "POST", "captainUsage", ownerRunner, noOrigin, true, (*Handler).serveUsage},
	{"/v1/reconcilers/{runnerID}", "DELETE", "reconcilerRetire", ownerRunner, noOrigin, false, (*Handler).serveReconciliation},
	{"/v1/reconcilers/{runnerID}/heartbeat", "POST", "reconcilerHeartbeat", runnerOnly, noOrigin, true, (*Handler).serveReconciliation},
	{"/v1/captains/{captainID}", "GET", "captain", boardReader, noOrigin, false, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}", "PUT", "captainHeartbeat", ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}/reinforcement", "PUT", "captainReinforce", ownerRunner, noOrigin, true, (*Handler).serveCaptains},
	{"/v1/captains/{captainID}/remove", "POST", "captainRemove", ownerOnly, browserOrigin, true, (*Handler).serveCaptains},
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
