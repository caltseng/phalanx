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
	// A Google viewer session may only read the board.
	if role == "viewer" && p != public && p != boardReader {
		return "Read-only viewer access"
	}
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

func (h *Handler) authorize(w http.ResponseWriter, r *http.Request, q *requestState, recheckIntake bool) bool {
	var err error
	q.publicOrigin = h.Google.publicOrigin()
	_, bearer := r.Header["Authorization"]
	local := q.route.policy.localAuthority() && h.localBoardAuthority(r)
	sessionEmail, sessionRole := "", ""
	if !local && !bearer {
		sessionEmail, _, sessionRole = h.Google.session(r)
	}
	if local {
		q.role = "local"
	} else if sessionRole != "" {
		// A Google browser session acts as the owner or a read-only viewer; any Authorization
		// header keeps machine auth.
		q.role, q.session = sessionRole, true
		q.actor = "google:" + sessionEmail
	} else {
		// Only an internal MCP call with an already verified intake bearer can
		// skip machine authentication. Google and the destination policy still apply.
		if !recheckIntake || !q.route.has(intakeScope) {
			q.role, q.writerID, err = h.authenticate(q.ctx, r, q.route.itemID, q.route.executionID)
		}
		// Google access tokens are only verified on intake-scope routes, so other routes
		// never call Google and refuse them as unknown bearers.
		if err == nil && q.role == "" && h.GoogleIntake != nil && q.route.has(intakeScope) {
			if token := bearerToken(r); token != "" {
				email, verifyErr := h.GoogleIntake.verify(q.ctx, token)
				switch verifyErr {
				case nil:
					q.role, q.actor = "intake", "google:"+email
				case errIntakeUnavailable:
					w.Header().Set("Retry-After", "5")
					writeJSON(w, 503, map[string]any{"detail": "Token verification unavailable"})
					return false
				case errIntakeRefused:
					writeJSON(w, 403, map[string]any{"detail": "Account not authorized"})
					return false
				}
			}
		}
	}
	if q.actor == "" {
		q.actor = q.role
	}
	if err != nil {
		h.failure(w, err)
		return false
	}
	if q.role == "" {
		challenge := "Bearer"
		if q.route.pattern == mcpPath && h.GoogleIntake != nil {
			challenge = h.mcpChallenge(r)
		}
		w.Header().Set("WWW-Authenticate", challenge)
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
	if q.role == "intake" {
		// A Google-token caller may only create, read and answer items.
		if q.route.policy != public && !q.route.has(intakeScope) {
			return "Intake-only access"
		}
	} else if message := q.route.policy.refusal(q.role); message != "" {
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
