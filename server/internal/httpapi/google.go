package httpapi

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	sessionCookie   = "__Host-phalanx-session"
	signInCookie    = "__Host-phalanx-signin"
	googleIssuer    = "https://accounts.google.com"
	googleAuthURL   = "https://accounts.google.com/o/oauth2/v2/auth"
	googleTokenURL  = "https://oauth2.googleapis.com/token"
	sessionLifetime = 12 * time.Hour
	signInLifetime  = 10 * time.Minute
)

// GoogleSignIn is optional owner or read-only viewer sign-in for the Scribe browser UI. It never
// applies to Authorization-header (machine) requests.
type GoogleSignIn struct {
	ClientID, ClientSecret, RedirectURL string
	// Allowed holds lower-case verified email addresses that act as the owner.
	Allowed map[string]bool
	// Viewers holds lower-case verified email addresses with read-only board access.
	// It is disjoint from Allowed.
	Viewers map[string]bool
	// Subjects pins allowlisted or viewer emails to their Google subject on every instance.
	Subjects      map[string]string
	SessionSecret []byte
	// Endpoint and clock overrides are for tests only.
	AuthURL, TokenURL string
	Client            *http.Client
	Now               func() time.Time

	mu sync.Mutex
	// subjects binds each unpinned allowlisted email to the first verified Google subject
	// this process sees for it; a different subject for the same email is refused.
	subjects map[string]string
}

// bind checks the Google subject for an allowlisted email against its configured pin,
// or else records or checks this process's first-seen subject.
func (g *GoogleSignIn) bind(email, subject string) bool {
	if pinned, ok := g.Subjects[email]; ok {
		return subtle.ConstantTimeCompare([]byte(pinned), []byte(subject)) == 1
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if bound, ok := g.subjects[email]; ok {
		return subtle.ConstantTimeCompare([]byte(bound), []byte(subject)) == 1
	}
	if g.subjects == nil {
		g.subjects = map[string]string{}
	}
	g.subjects[email] = subject
	return true
}

func (g *GoogleSignIn) now() time.Time {
	if g.Now != nil {
		return g.Now()
	}
	return time.Now()
}

func (g *GoogleSignIn) sign(kind, payload string) string {
	mac := hmac.New(sha256.New, g.SessionSecret)
	mac.Write([]byte(kind + "\x00" + payload))
	encoded := base64.RawURLEncoding
	return encoded.EncodeToString([]byte(payload)) + "." + encoded.EncodeToString(mac.Sum(nil))
}

// open returns the payload fields of a value produced by sign for the same kind.
func (g *GoogleSignIn) open(kind, value string, fields int) ([]string, bool) {
	encoded := base64.RawURLEncoding
	body, signature, found := strings.Cut(value, ".")
	payload, err := encoded.DecodeString(body)
	if !found || err != nil {
		return nil, false
	}
	expected := g.sign(kind, string(payload))
	if subtle.ConstantTimeCompare([]byte(expected), []byte(body+"."+signature)) != 1 {
		return nil, false
	}
	parts := strings.Split(string(payload), "\n")
	if len(parts) != fields {
		return nil, false
	}
	expires, err := strconv.ParseInt(parts[0], 10, 64)
	if err != nil || g.now().Unix() >= expires {
		return nil, false
	}
	return parts[1:], true
}

func randomValue() string {
	data := make([]byte, 32)
	rand.Read(data)
	return base64.RawURLEncoding.EncodeToString(data)
}

func (g *GoogleSignIn) issue(kind string, lifetime time.Duration, fields ...string) string {
	expires := strconv.FormatInt(g.now().Add(lifetime).Unix(), 10)
	return g.sign(kind, strings.Join(append([]string{expires}, fields...), "\n"))
}

// role is the browser role the current configuration grants an email: "owner",
// "viewer" or "" when it is not listed.
func (g *GoogleSignIn) role(email string) string {
	switch {
	case g.Allowed[email]:
		return "owner"
	case g.Viewers[email]:
		return "viewer"
	}
	return ""
}

// session returns the signed-in email, Google subject and role, rechecking the current
// allowlists and the email's bound subject.
func (g *GoogleSignIn) session(r *http.Request) (string, string, string) {
	if g == nil {
		return "", "", ""
	}
	cookie, err := r.Cookie(sessionCookie)
	if err != nil {
		return "", "", ""
	}
	fields, ok := g.open("session", cookie.Value, 4)
	if !ok {
		return "", "", ""
	}
	role := g.role(fields[0])
	if role == "" || !ValidSubject(fields[1]) || !g.bind(fields[0], fields[1]) {
		return "", "", ""
	}
	return fields[0], fields[1], role
}

func setCookie(w http.ResponseWriter, name, value string, lifetime time.Duration, sameSite http.SameSite) {
	maxAge := int(lifetime / time.Second)
	if value == "" {
		maxAge = -1
	}
	http.SetCookie(w, &http.Cookie{Name: name, Value: value, Path: "/", MaxAge: maxAge,
		HttpOnly: true, Secure: true, SameSite: sameSite})
}

func noStore(w http.ResponseWriter) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
}

func (h *Handler) serveSignInState(w http.ResponseWriter, r *http.Request, q *requestState) {
	noStore(w)
	var email, subject, role any
	if value, sub, granted := h.Google.session(r); value != "" {
		email, subject, role = value, sub, granted
	}
	writeJSON(w, 200, map[string]any{"google": h.Google != nil, "email": email, "subject": subject, "role": role})
}

func (h *Handler) serveGoogleStart(w http.ResponseWriter, r *http.Request, q *requestState) {
	g := h.Google
	if g == nil {
		writeJSON(w, 404, map[string]any{"detail": "Google sign-in is not configured"})
		return
	}
	// The sign-in cookie must be set on the host Google redirects back to, so a start on
	// another host (e.g. the run.app URL behind a custom domain) moves to the public origin
	// first. The marker stops a loop behind a proxy that rewrites Host.
	public := g.publicOrigin()
	if host := strings.TrimPrefix(strings.TrimPrefix(public, "https://"), "http://"); public != "" &&
		!strings.EqualFold(r.Host, host) && r.URL.Query().Get("canonical") == "" {
		noStore(w)
		http.Redirect(w, r, public+"/operator/auth/google/start?canonical=1", http.StatusFound)
		return
	}
	state, nonce, verifier := randomValue(), randomValue(), randomValue()
	// Lax: the callback is a top-level cross-site navigation from Google.
	setCookie(w, signInCookie, g.issue("signin", signInLifetime, state, nonce, verifier), signInLifetime, http.SameSiteLaxMode)
	challenge := sha256.Sum256([]byte(verifier))
	target := g.AuthURL
	if target == "" {
		target = googleAuthURL
	}
	query := url.Values{
		"client_id": {g.ClientID}, "redirect_uri": {g.RedirectURL}, "response_type": {"code"},
		"scope": {"openid email"}, "state": {state}, "nonce": {nonce}, "prompt": {"select_account"},
		"code_challenge": {base64.RawURLEncoding.EncodeToString(challenge[:])}, "code_challenge_method": {"S256"},
	}
	noStore(w)
	http.Redirect(w, r, target+"?"+query.Encode(), http.StatusFound)
}

func (h *Handler) serveGoogleCallback(w http.ResponseWriter, r *http.Request, q *requestState) {
	g := h.Google
	if g == nil {
		writeJSON(w, 404, map[string]any{"detail": "Google sign-in is not configured"})
		return
	}
	noStore(w)
	finish := func(outcome string) {
		setCookie(w, signInCookie, "", 0, http.SameSiteLaxMode)
		http.Redirect(w, r, "/operator/?signin="+outcome, http.StatusFound)
	}
	cookie, err := r.Cookie(signInCookie)
	if err != nil {
		finish("expired")
		return
	}
	fields, ok := g.open("signin", cookie.Value, 4)
	values := r.URL.Query()
	if !ok || subtle.ConstantTimeCompare([]byte(fields[0]), []byte(values.Get("state"))) != 1 {
		finish("expired")
		return
	}
	if values.Get("error") != "" || values.Get("code") == "" {
		finish("cancelled")
		return
	}
	email, subject, err := g.exchange(q.ctx, values.Get("code"), fields[1], fields[2])
	if err != nil {
		if h.Logger != nil {
			// Never log codes, tokens or claims.
			h.Logger.Warn("Google sign-in failed", "reason", err.Error())
		}
		finish("failed")
		return
	}
	if g.role(email) == "" || !g.bind(email, subject) {
		finish("refused")
		return
	}
	setCookie(w, sessionCookie, g.issue("session", sessionLifetime, email, subject, randomValue()), sessionLifetime, http.SameSiteStrictMode)
	finish("ok")
}

func (h *Handler) serveSignOut(w http.ResponseWriter, r *http.Request, q *requestState) {
	noStore(w)
	if !strictSameOrigin(r, h.Google.publicOrigin()) {
		writeJSON(w, 403, map[string]any{"detail": "Browser writes require a same-origin request"})
		return
	}
	setCookie(w, sessionCookie, "", 0, http.SameSiteStrictMode)
	w.WriteHeader(http.StatusNoContent)
}

// strictSameOrigin requires an Origin header naming this server (or its configured public
// origin), as browsers send on every non-GET fetch. Cookie-authenticated writes use it so
// no cross-site form can act.
func strictSameOrigin(r *http.Request, public string) bool {
	origins := r.Header.Values("Origin")
	return len(origins) == 1 && originMatches(r, origins[0], public) && sameOrigin(r, public)
}

// publicOrigin is the browser origin of the configured redirect URL, or "" when
// Google sign-in is disabled.
func (g *GoogleSignIn) publicOrigin() string {
	if g == nil {
		return ""
	}
	u, err := url.Parse(g.RedirectURL)
	if err != nil || u.Scheme == "" || u.Host == "" {
		return ""
	}
	scheme, host := strings.ToLower(u.Scheme), strings.ToLower(u.Host)
	// Browsers omit the default port from Origin.
	if (scheme == "https" && u.Port() == "443") || (scheme == "http" && u.Port() == "80") {
		host = strings.TrimSuffix(host, ":"+u.Port())
	}
	return scheme + "://" + host
}

var errSignIn = errors.New("invalid Google token response")

// ValidSubject accepts an OpenID Connect sub of 1-255 printable ASCII characters
// (Google's are numeric). Excluding whitespace keeps it safe in the signed payload.
func ValidSubject(subject string) bool {
	if subject == "" || len(subject) > 255 {
		return false
	}
	for i := 0; i < len(subject); i++ {
		if subject[i] <= ' ' || subject[i] > '~' {
			return false
		}
	}
	return true
}

// exchange redeems the code directly with Google's token endpoint over TLS and
// validates the returned ID token's claims, returning its email and subject. OpenID
// Connect Core 3.1.3.7 permits TLS server validation in place of the token signature
// for this direct exchange.
func (g *GoogleSignIn) exchange(ctx context.Context, code, nonce, verifier string) (string, string, error) {
	endpoint := g.TokenURL
	if endpoint == "" {
		endpoint = googleTokenURL
	}
	client := g.Client
	if client == nil {
		client = &http.Client{Timeout: 10 * time.Second}
	}
	form := url.Values{"code": {code}, "client_id": {g.ClientID}, "client_secret": {g.ClientSecret},
		"redirect_uri": {g.RedirectURL}, "grant_type": {"authorization_code"}, "code_verifier": {verifier}}
	request, err := http.NewRequestWithContext(ctx, "POST", endpoint, strings.NewReader(form.Encode()))
	if err != nil {
		return "", "", err
	}
	request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	request.Header.Set("Accept", "application/json")
	response, err := client.Do(request)
	if err != nil {
		return "", "", errors.New("token endpoint unreachable")
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 1<<20))
	if err != nil || response.StatusCode != 200 {
		return "", "", errors.New("token endpoint returned HTTP " + strconv.Itoa(response.StatusCode))
	}
	var body struct {
		IDToken string `json:"id_token"`
	}
	if json.Unmarshal(data, &body) != nil {
		return "", "", errSignIn
	}
	parts := strings.Split(body.IDToken, ".")
	if len(parts) != 3 {
		return "", "", errSignIn
	}
	payload, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", "", errSignIn
	}
	var claims struct {
		Issuer        string          `json:"iss"`
		Audience      json.RawMessage `json:"aud"`
		Expires       int64           `json:"exp"`
		Nonce         string          `json:"nonce"`
		Subject       string          `json:"sub"`
		Email         string          `json:"email"`
		EmailVerified any             `json:"email_verified"`
	}
	if json.Unmarshal(payload, &claims) != nil {
		return "", "", errSignIn
	}
	var audiences []string
	if json.Unmarshal(claims.Audience, &audiences) != nil {
		var single string
		if json.Unmarshal(claims.Audience, &single) != nil {
			return "", "", errSignIn
		}
		audiences = []string{single}
	}
	switch {
	case claims.Issuer != googleIssuer && claims.Issuer != "accounts.google.com":
		return "", "", errors.New("unexpected issuer")
	case len(audiences) != 1 || audiences[0] != g.ClientID:
		return "", "", errors.New("unexpected audience")
	case g.now().Unix() >= claims.Expires:
		return "", "", errors.New("expired ID token")
	case subtle.ConstantTimeCompare([]byte(claims.Nonce), []byte(nonce)) != 1:
		return "", "", errors.New("nonce mismatch")
	case !ValidSubject(claims.Subject):
		return "", "", errors.New("invalid subject")
	case claims.EmailVerified != true && claims.EmailVerified != "true":
		return "", "", errors.New("email not verified")
	}
	return strings.ToLower(claims.Email), claims.Subject, nil
}
