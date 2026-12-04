package httpapi

import "net/http"

type accessPolicy uint8

const (
	public accessPolicy = iota
	authenticated
	ownerOnly
	runnerOnly
	writerOnly
	ownerRunner
	boardReader
	boardOwner
)

type originRule uint8

const (
	noOrigin originRule = iota
	browserOrigin
	localOrigin
	browserAndLocalOrigin
)

func (p accessPolicy) localAuthority() bool {
	return p == boardReader || p == boardOwner
}

func (p accessPolicy) refusal(role string) string {
	switch p {
	case ownerOnly, boardOwner:
		if role != "owner" && !(p == boardOwner && role == "local") {
			return "Owner token required"
		}
	case runnerOnly:
		if role != "runner" {
			return "Runner token required"
		}
	case writerOnly:
		if role != "writer" {
			return "Writer token required"
		}
	case ownerRunner:
		if role != "owner" && role != "runner" {
			return "Owner or runner token required"
		}
	}
	return ""
}

func (h *Handler) authorize(w http.ResponseWriter, r *http.Request, q *requestState) bool {
	var err error
	q.publicOrigin = h.Google.publicOrigin()
	if q.route.policy.localAuthority() && h.localBoardAuthority(r) {
		q.role = "local"
	} else if _, bearer := r.Header["Authorization"]; !bearer && h.Google.sessionEmail(r) != "" {
		// A Google browser session acts as the owner; any Authorization header keeps machine auth.
		q.role, q.session = "owner", true
		q.actor = "google:" + h.Google.sessionEmail(r)
	} else {
		q.role, q.writerID, err = h.authenticate(q.ctx, r, q.route.itemID, q.route.executionID)
	}
	if q.actor == "" {
		q.actor = q.role
	}
	if err != nil {
		h.failure(w, err)
		return false
	}
	if q.role == "" {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeJSON(w, 401, map[string]any{"detail": "Valid bearer token required"})
		return false
	}
	if q.role == "out_of_scope" {
		writeJSON(w, 403, map[string]any{"detail": "This writer token is scoped to another item"})
		return false
	}
	if message := q.refusal(r); message != "" {
		writeJSON(w, 403, map[string]any{"detail": message})
		return false
	}
	return true
}

func (q *requestState) refusal(r *http.Request) string {
	origin := q.route.origin
	if q.role == "local" && (origin == localOrigin || origin == browserAndLocalOrigin) && !localBoardOrigin(r) {
		return "Local dashboard actions require a same-origin request"
	}
	if message := q.route.policy.refusal(q.role); message != "" {
		return message
	}
	if q.session && r.Method != "GET" && r.Method != "HEAD" && !strictSameOrigin(r, q.publicOrigin) {
		return "Browser session writes require a same-origin request"
	}
	if (origin == browserOrigin || origin == browserAndLocalOrigin) && !sameOrigin(r, q.publicOrigin) {
		return "Browser writes require a same-origin request"
	}
	return ""
}
