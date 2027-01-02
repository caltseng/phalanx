package httpapi

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/contract"
)

type routeHandler func(*Handler, http.ResponseWriter, *http.Request, *requestState)
type routeMatcher func(path, method string) (route, string)

type routeOptions uint8

const (
	noOptions routeOptions = 0
	// jsonBody reads and decodes a JSON body and requires it to be present.
	jsonBody routeOptions = 1 << iota
	// optionalBody reads and decodes a JSON body but accepts an empty one.
	optionalBody
	// keyOptional accepts and validates an Idempotency-Key header.
	keyOptional
	// keyRequired also rejects requests without an Idempotency-Key header.
	keyRequired
	// createdStatus answers successful requests with 201 instead of 200.
	createdStatus
	// pathWithQuery defers path validation issues to the handler, which reports
	// them together with query validation issues.
	pathWithQuery
	// intakeScope also admits the Google-token intake role (create, read and answer items,
	// directly or through the MCP endpoint).
	intakeScope
)

type routeSpec struct {
	pattern string
	method  string
	name    string
	policy  accessPolicy
	origin  originRule
	options routeOptions
	serve   routeHandler
}

func (spec *routeSpec) has(option routeOptions) bool { return spec.options&option != 0 }

func (spec *routeSpec) readsBody() bool { return spec.has(jsonBody | optionalBody) }

func (spec *routeSpec) status() int {
	if spec.has(createdStatus) {
		return 201
	}
	return 200
}

type route struct {
	*routeSpec
	itemID, executionID, captainID, runnerID, writerID, passID string
	repositoryID, number, label, revision                      string
}

type requestState struct {
	ctx            context.Context
	route          route
	match          routeMatcher
	input          any
	keys           []string
	key            *string
	bodyPresent    bool
	role, writerID string
	captainActor   string // Captain ID from a validated mutation, taking precedence over headers
	actor          string // authenticated principal: "google:<email>" for sessions, else the role
	session        bool   // owner role from a Google browser session cookie
	publicOrigin   string // operator-configured public origin also accepted as same-origin
	pathIssues     []contract.Issue
	pathNumber     json.Number
}

// Ordering selects the path fallback and the order of methods in Allow.
var routes = []routeSpec{
	{"/", "GET", "landing", public, noOrigin, noOptions, (*Handler).serveLanding},
	{"/", "HEAD", "landing", public, noOrigin, noOptions, (*Handler).serveLanding},
	{"/health", "GET", "health", public, noOrigin, noOptions, (*Handler).serveHealth},
	{"/v1/owner/status", "GET", "owner", ownerOnly, noOrigin, noOptions, (*Handler).serveRole},
	{"/v1/runner/status", "GET", "runner", runnerOnly, noOrigin, noOptions, (*Handler).serveRole},
	{"/v1/owner/inbox", "GET", "inbox", ownerOnly, noOrigin, intakeScope, (*Handler).serveInbox},
	{"/v1/writer/attempt", "POST", "writerAttempt", writerOnly, noOrigin, noOptions, (*Handler).serveWriterAttempt},
	{"/v1/writer", "GET", "writerCurrent", writerOnly, noOrigin, noOptions, (*Handler).serveWriterCurrent},
	{"/v1/writer/progress", "POST", "writerProgress", writerOnly, noOrigin, jsonBody, serveWriterProgress},
	{"/v1/writer/capacity", "POST", "writerCapacity", writerOnly, noOrigin, jsonBody, serveWriterCapacity},
	{"/v1/writer/review", "POST", "writerReview", writerOnly, noOrigin, jsonBody, serveWriterReview},
	{"/v1/writer/pre-merge", "POST", "writerPreMerge", writerOnly, noOrigin, jsonBody, serveWriterPreMerge},
	{"/v1/writer/merge-request", "POST", "writerMergeRequest", writerOnly, noOrigin, jsonBody, serveWriterMergeRequest},
	{"/v1/writer/usage", "POST", "writerUsage", writerOnly, noOrigin, jsonBody, (*Handler).serveWriterUsage},
	{"/v1/issue-scout", "GET", "scoutStatus", boardReader, noOrigin, noOptions, (*Handler).serveScoutStatus},
	{"/v1/issue-scout/imports", "GET", "scoutImports", boardReader, noOrigin, noOptions, (*Handler).serveScoutImports},
	{"/v1/issue-scout/settings", "PUT", "scoutSettings", ownerOnly, browserOrigin, jsonBody, serveScoutSettings},
	{"/v1/issue-scout/claim", "POST", "scoutClaim", ownerRunner, noOrigin, jsonBody, serveScoutClaim},
	{"/v1/flags", "PUT", "flagWrite", ownerRunner, noOrigin, jsonBody, serveFlagWrite},
	{"/v1/flags", "GET", "flags", boardReader, noOrigin, noOptions, (*Handler).serveFlags},
	{"/v1/flags/clear", "POST", "flagClear", ownerRunner, noOrigin, jsonBody, serveFlagClear},
	{"/v1/operator/executions", "GET", "operatorList", boardReader, noOrigin, noOptions, (*Handler).serveOperatorList},
	{"/v1/operator/execution-pages", "GET", "operatorExecutionPages", boardReader, noOrigin, noOptions, (*Handler).serveOperatorExecutionPages},
	{"/v1/operator/deployment-candidates", "GET", "deploymentCandidates", boardReader, noOrigin, noOptions, (*Handler).serveDeploymentCandidates},
	{"/v1/operator/overview", "GET", "operatorOverview", boardReader, noOrigin, noOptions, (*Handler).serveOperatorOverview},
	{"/v1/operator/pickup-links", "GET", "operatorPickupLinks", boardReader, noOrigin, noOptions, (*Handler).serveOperatorPickupLinks},
	{"/v1/muster/status", "GET", "musterStatus", ownerRunner, noOrigin, noOptions, (*Handler).serveMusterStatus},
	{"/operator/api/repositories", "GET", "repositories", boardOwner, localOrigin, noOptions, (*Handler).serveRepositories},
	{"/operator/api/items", "POST", "intake", boardOwner, browserAndLocalOrigin, jsonBody | keyOptional | createdStatus, serveIntake},
	{"/operator/api/items/{itemID}/executions/{executionID}/retry-finalization", "POST", "retryFinalization", boardOwner, browserAndLocalOrigin, jsonBody | keyOptional, serveRetryFinalization},
	{"/operator/api/dispatch/settings", "GET", "dispatch", boardOwner, localOrigin, noOptions, (*Handler).serveDispatch},
	{"/operator/api/dispatch/settings", "PUT", "setDispatch", boardOwner, browserAndLocalOrigin, jsonBody, serveSetDispatch},
	{"/operator/", "GET", "operatorShell", public, noOrigin, noOptions, (*Handler).serveOperatorShell},
	{"/operator/queue", "GET", "operatorShell", public, noOrigin, noOptions, (*Handler).serveOperatorShell},
	{"/operator/history", "GET", "operatorShell", public, noOrigin, noOptions, (*Handler).serveOperatorShell},
	{"/operator/auth/session", "GET", "signInState", public, noOrigin, noOptions, (*Handler).serveSignInState},
	{"/operator/auth/google/start", "GET", "googleStart", public, noOrigin, noOptions, (*Handler).serveGoogleStart},
	{"/operator/auth/google/callback", "GET", "googleCallback", public, noOrigin, noOptions, (*Handler).serveGoogleCallback},
	{"/operator/auth/signout", "POST", "signOut", public, noOrigin, noOptions, (*Handler).serveSignOut},
	{"/openapi.json", "GET", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/openapi.json", "HEAD", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/mcp", "POST", "mcp", ownerOnly, noOrigin, jsonBody | intakeScope, (*Handler).serveMCP},
	{"/mcp", "GET", "mcpStream", ownerOnly, noOrigin, intakeScope, (*Handler).serveMCPStream},
	{"/.well-known/oauth-protected-resource", "GET", "mcpMetadata", public, noOrigin, noOptions, (*Handler).serveMCPMetadata},
	{"/.well-known/oauth-protected-resource/mcp", "GET", "mcpMetadata", public, noOrigin, noOptions, (*Handler).serveMCPMetadata},
	{"/favicon.ico", "GET", "favicon", public, noOrigin, noOptions, (*Handler).serveFavicon},
	{"/favicon.ico", "HEAD", "favicon", public, noOrigin, noOptions, (*Handler).serveFavicon},
	{"/docs", "GET", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/docs", "HEAD", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "GET", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/docs/oauth2-redirect", "HEAD", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/redoc", "GET", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/redoc", "HEAD", "documentation", public, noOrigin, noOptions, (*Handler).serveDocumentationRoute},
	{"/v1/merge-authorizations", "GET", "mergeAuthorizations", ownerRunner, noOrigin, noOptions, (*Handler).serveMergeAuthorizations},
	{"/v1/merge-authorizations", "POST", "mergeAuthorize", ownerOnly, browserOrigin, jsonBody, serveMergeAuthorize},
	{"/v1/merge-authorizations/withdraw", "POST", "mergeWithdraw", ownerOnly, browserOrigin, jsonBody, serveMergeWithdraw},
	{"/v1/dispatch/settings", "GET", "dispatch", boardReader, noOrigin, noOptions, (*Handler).serveDispatch},
	{"/v1/dispatch/settings", "PUT", "setDispatch", ownerOnly, browserOrigin, jsonBody, serveSetDispatch},
	{"/v1/handoffs", "POST", "handoff", ownerOnly, browserOrigin, jsonBody | keyRequired, serveHandoff},
	{"/v1/captains", "GET", "captains", boardReader, noOrigin, noOptions, (*Handler).serveCaptains},
	{"/v1/captains", "POST", "captainRegister", ownerRunner, noOrigin, jsonBody | keyOptional | createdStatus, serveCaptainRegister},
	{"/v1/captains/current", "GET", "captainCurrent", boardReader, noOrigin, noOptions, (*Handler).serveCaptainCurrent},
	{"/v1/session-archives", "GET", "archiveRead", ownerRunner, noOrigin, noOptions, (*Handler).serveArchiveRead},
	{"/v1/session-archives", "PUT", "archiveWrite", ownerRunner, noOrigin, jsonBody, serveArchiveWrite},
	{"/v1/repositories", "GET", "repositories", authenticated, noOrigin, intakeScope, (*Handler).serveRepositories},
	{"/v1/repositories", "POST", "register", ownerOnly, noOrigin, jsonBody, serveRegister},
	{"/v1/repositories/{repositoryID}/issue-closures", "GET", "issueClosures", runnerOnly, noOrigin, noOptions, (*Handler).serveIssueClosures},
	{"/v1/issue-closure-discovery", "GET", "issueClosureDiscovery", runnerOnly, noOrigin, noOptions, (*Handler).serveIssueClosureDiscovery},
	{"/v1/items", "POST", "intake", ownerOnly, browserOrigin, jsonBody | keyOptional | createdStatus | intakeScope, serveIntake},
	{"/operator/assets/{asset...}", "GET", "operatorAsset", public, noOrigin, noOptions, (*Handler).serveOperatorAsset},
	{"/operator/assets/{asset...}", "HEAD", "operatorAsset", public, noOrigin, noOptions, (*Handler).serveOperatorAsset},
	{"/operator/items/{itemID}", "GET", "operatorShell", public, noOrigin, noOptions, (*Handler).serveOperatorShell},
	{"/operator/executions/{executionID}", "GET", "operatorShell", public, noOrigin, noOptions, (*Handler).serveOperatorShell},
	{"/operator/api/issue-scout/{repositoryID}/{number}/decision", "POST", "scoutDecision", boardOwner, browserAndLocalOrigin, jsonBody, serveScoutDecision},
	{"/operator/api/issue-scout/settings", "PUT", "scoutSettings", boardOwner, browserAndLocalOrigin, jsonBody, serveScoutSettings},
	{"/v1/operator/items/{itemID}", "GET", "operatorItem", boardReader, noOrigin, noOptions, (*Handler).serveOperatorItem},
	{"/v1/operator/groups/{label}", "GET", "operatorGroup", boardReader, noOrigin, pathWithQuery, (*Handler).serveOperatorGroup},
	{"/v1/operator/executions/{executionID}/timeline", "GET", "operatorTimeline", boardReader, noOrigin, pathWithQuery, (*Handler).serveOperatorTimeline},
	{"/v1/issue-scout/passes/{passID}/page", "POST", "scoutPage", ownerRunner, noOrigin, jsonBody, serveScoutPage},
	{"/v1/issue-scout/passes/{passID}/candidates", "POST", "scoutCandidates", ownerRunner, noOrigin, jsonBody, serveScoutCandidates},
	{"/v1/issue-scout/passes/{passID}/failure", "POST", "scoutFailure", ownerRunner, noOrigin, jsonBody, serveScoutFailure},
	{"/v1/issue-scout/issues/{repositoryID}/{number}/decision", "POST", "scoutDecision", ownerOnly, browserOrigin, jsonBody, serveScoutDecision},
	{"/v1/items/{itemID}", "GET", "inspect", authenticated, noOrigin, intakeScope, (*Handler).serveInspect},
	{"/v1/items/{itemID}/title", "GET", "title", ownerOnly, noOrigin, noOptions, (*Handler).serveTitle},
	{"/v1/items/{itemID}/title", "PUT", "setTitle", ownerOnly, browserOrigin, jsonBody | keyRequired, serveSetTitle},
	{"/v1/items/{itemID}/executions", "GET", "history", authenticated, noOrigin, noOptions, (*Handler).serveHistory},
	{"/v1/items/{itemID}/captain-actions", "POST", "captainAction", ownerRunner, noOrigin, jsonBody | keyOptional | createdStatus, serveCaptainAction},
	{"/v1/items/{itemID}/executions/{executionID}", "PATCH", "steer", ownerOnly, noOrigin, jsonBody | keyOptional, serveSteer},
	{"/v1/items/{itemID}/executions/{executionID}/timeline", "GET", "timeline", authenticated, noOrigin, noOptions, (*Handler).serveTimeline},
	{"/v1/items/{itemID}/executions/{executionID}/report", "GET", "report", boardReader, noOrigin, noOptions, (*Handler).serveReport},
	{"/v1/items/{itemID}/executions/{executionID}/github-observation", "POST", "githubObservation", runnerOnly, noOrigin, jsonBody, serveGithubObservation},
	{"/v1/items/{itemID}/executions/{executionID}/quarantine-soak", "POST", "quarantineSoak", runnerOnly, noOrigin, jsonBody, serveQuarantineSoak},
	{"/v1/items/{itemID}/executions/{executionID}/issue-closure", "POST", "issueClosure", runnerOnly, noOrigin, jsonBody, serveIssueClosure},
	{"/v1/items/{itemID}/executions/{executionID}/local-checks", "POST", "localChecks", runnerOnly, noOrigin, jsonBody, serveLocalChecks},
	{"/v1/items/{itemID}/executions/{executionID}/cancel", "POST", "cancel", ownerOnly, noOrigin, jsonBody | keyOptional, stopRequest(application.Cancel)},
	{"/v1/items/{itemID}/executions/{executionID}/close-failure", "POST", "closeFailure", ownerOnly, noOrigin, jsonBody | keyOptional, stopRequest(application.CloseFailure)},
	{"/v1/items/{itemID}/executions/{executionID}/retry-finalization", "POST", "retryFinalization", ownerOnly, noOrigin, jsonBody | keyOptional, serveRetryFinalization},
	{"/v1/items/{itemID}/executions/{executionID}/hold", "POST", "workHold", ownerRunner, noOrigin, jsonBody | keyOptional, serveWorkHold},
	{"/v1/items/{itemID}/executions/{executionID}/external-delivery", "POST", "externalDelivery", ownerRunner, noOrigin, jsonBody | keyOptional, serveExternalDelivery},
	{"/v1/items/{itemID}/executions/{executionID}/host-merge", "POST", "hostMerge", runnerOnly, noOrigin, jsonBody, serveHostMerge},
	{"/v1/items/{itemID}/executions/{executionID}/flag-review", "POST", "flagReview", ownerRunner, noOrigin, jsonBody | keyOptional, serveFlagReview},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "POST", "writerRegister", ownerRunner, noOrigin, jsonBody, serveWriterRegister},
	{"/v1/items/{itemID}/executions/{executionID}/writer", "PATCH", "writerUpdate", ownerRunner, noOrigin, jsonBody, serveWriterUpdate},
	{"/v1/items/{itemID}/executions/{executionID}/result", "POST", "writerResult", writerOnly, noOrigin, jsonBody | keyOptional, serveWriterResult},
	{"/v1/items/{itemID}/executions/{executionID}/stop-confirmed", "POST", "writerStop", writerOnly, noOrigin, jsonBody | keyOptional, serveWriterStop},
	{"/v1/items/{itemID}/executions/{executionID}/reply", "POST", "reply", ownerOnly, noOrigin, jsonBody | keyRequired | intakeScope, serveReply},
	{"/v1/items/{itemID}/executions/{executionID}/rerun", "POST", "rerun", ownerOnly, noOrigin, jsonBody | keyOptional, serveRerun},
	{"/v1/items/{itemID}/executions/{executionID}/writer/withdraw", "POST", "writerWithdraw", ownerRunner, noOrigin, jsonBody, serveWriterWithdraw},
	{"/v1/items/{itemID}/executions/{executionID}/drafts/{revision}", "GET", "draft", authenticated, noOrigin, noOptions, (*Handler).serveDraft},
	{"/v1/items/{itemID}/executions/{executionID}/writers/{writerID}/usage", "POST", "captainUsage", ownerRunner, noOrigin, jsonBody, (*Handler).serveCaptainUsage},
	{"/v1/reconcilers/{runnerID}", "DELETE", "reconcilerRetire", ownerRunner, noOrigin, noOptions, (*Handler).serveReconcilerRetire},
	{"/v1/reconcilers/{runnerID}/heartbeat", "POST", "reconcilerHeartbeat", runnerOnly, noOrigin, optionalBody, (*Handler).serveReconcilerHeartbeat},
	{"/v1/captains/{captainID}", "GET", "captain", boardReader, noOrigin, noOptions, (*Handler).serveCaptain},
	{"/v1/captains/{captainID}", "PUT", "captainHeartbeat", ownerRunner, noOrigin, jsonBody, serveCaptainHeartbeat},
	{"/v1/captains/{captainID}/briefing", "GET", "captainBriefing", ownerRunner, noOrigin, noOptions, (*Handler).serveCaptainBriefing},
	{"/v1/captains/{captainID}/briefing", "PUT", "captainBriefingPrepare", ownerRunner, noOrigin, jsonBody, serveCaptainBriefingPrepare},
	{"/v1/captains/{captainID}/briefing/ack", "POST", "captainBriefingAck", ownerRunner, noOrigin, jsonBody, serveCaptainBriefingAck},
	{"/v1/captains/{captainID}/reinforcement", "PUT", "captainReinforce", ownerRunner, noOrigin, jsonBody, serveCaptainReinforce},
	{"/v1/captains/{captainID}/quota", "PUT", "captainQuota", ownerRunner, noOrigin, jsonBody, (*Handler).serveCaptainQuota},
	{"/v1/captains/{captainID}/remove", "POST", "captainRemove", ownerOnly, browserOrigin, jsonBody, serveCaptainRemove},
	{"/v1/captains/{captainID}/retire", "POST", "captainRetire", ownerRunner, noOrigin, jsonBody, serveCaptainRetire},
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
