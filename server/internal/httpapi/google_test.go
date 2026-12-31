package httpapi

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

type googleFixture struct {
	t        *testing.T
	handler  *Handler
	google   *GoogleSignIn
	claims   map[string]any
	exchange url.Values
	calls    int
	now      time.Time
	subject  string
}

func newGoogleFixture(t *testing.T) *googleFixture {
	f := &googleFixture{t: t, now: time.Unix(1_800_000_000, 0), subject: "110169484474386276334"}
	token := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.calls++
		r.ParseForm()
		f.exchange = r.PostForm
		encode := func(value any) string {
			data, _ := json.Marshal(value)
			return base64.RawURLEncoding.EncodeToString(data)
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"access_token": "unused",
			"id_token": encode(map[string]any{"alg": "RS256"}) + "." + encode(f.claims) + ".c2lnbmF0dXJl"})
	}))
	t.Cleanup(token.Close)
	f.google = &GoogleSignIn{ClientID: "client.apps.googleusercontent.com", ClientSecret: "client-secret",
		RedirectURL: "https://phalanx.example/operator/auth/google/callback",
		Allowed:     map[string]bool{"owner@example.com": true}, SessionSecret: []byte(strings.Repeat("s", 32)),
		AuthURL: "https://accounts.example/auth", TokenURL: token.URL, Client: token.Client(),
		Now: func() time.Time { return f.now }}
	f.handler = &Handler{Owner: strings.Repeat("o", 32), Runner: strings.Repeat("r", 32), Google: f.google}
	return f
}

func (f *googleFixture) serve(method, path string, cookies []*http.Cookie, headers map[string]string) *httptest.ResponseRecorder {
	request := httptest.NewRequest(method, "https://phalanx.example"+path, nil)
	for _, cookie := range cookies {
		request.AddCookie(cookie)
	}
	for name, value := range headers {
		request.Header.Set(name, value)
	}
	response := httptest.NewRecorder()
	f.handler.ServeHTTP(response, request)
	return response
}

func cookieNamed(response *httptest.ResponseRecorder, name string) *http.Cookie {
	for _, cookie := range response.Result().Cookies() {
		if cookie.Name == name {
			return cookie
		}
	}
	return nil
}

// start begins sign-in and returns the sign-in cookie and Google authorization query.
func (f *googleFixture) start() (*http.Cookie, url.Values) {
	response := f.serve("GET", "/operator/auth/google/start", nil, nil)
	if response.Code != http.StatusFound {
		f.t.Fatalf("start status %d", response.Code)
	}
	cookie := cookieNamed(response, signInCookie)
	if cookie == nil || !cookie.HttpOnly || !cookie.Secure || cookie.SameSite != http.SameSiteLaxMode || cookie.Path != "/" {
		f.t.Fatalf("unsafe sign-in cookie %+v", cookie)
	}
	location, _ := url.Parse(response.Header().Get("Location"))
	query := location.Query()
	f.claims = map[string]any{"iss": "https://accounts.google.com", "aud": f.google.ClientID,
		"exp": f.now.Add(time.Hour).Unix(), "nonce": query.Get("nonce"), "sub": f.subject,
		"email": "Owner@Example.com", "email_verified": true}
	return cookie, query
}

func (f *googleFixture) callback(cookie *http.Cookie, query string) (*httptest.ResponseRecorder, string) {
	var cookies []*http.Cookie
	if cookie != nil {
		cookies = append(cookies, cookie)
	}
	response := f.serve("GET", "/operator/auth/google/callback?"+query, cookies, nil)
	location := response.Header().Get("Location")
	if response.Code != http.StatusFound || !strings.HasPrefix(location, "/operator/?signin=") {
		f.t.Fatalf("callback status %d location %q", response.Code, location)
	}
	return response, strings.TrimPrefix(location, "/operator/?signin=")
}

func (f *googleFixture) signIn() *http.Cookie {
	cookie, query := f.start()
	response, outcome := f.callback(cookie, url.Values{"state": {query.Get("state")}, "code": {"code"}}.Encode())
	session := cookieNamed(response, sessionCookie)
	if outcome != "ok" || session == nil {
		f.t.Fatalf("sign-in outcome %q", outcome)
	}
	return session
}

func TestGoogleSignInIssuesSecureOwnerSession(t *testing.T) {
	f := newGoogleFixture(t)
	cookie, query := f.start()
	for name, want := range map[string]string{"client_id": f.google.ClientID, "redirect_uri": f.google.RedirectURL,
		"response_type": "code", "scope": "openid email", "code_challenge_method": "S256"} {
		if query.Get(name) != want {
			t.Errorf("%s = %q, want %q", name, query.Get(name), want)
		}
	}
	if query.Get("state") == "" || query.Get("nonce") == "" || query.Get("state") == query.Get("nonce") {
		t.Fatalf("state/nonce not independent random values: %v", query)
	}
	response, outcome := f.callback(cookie, url.Values{"state": {query.Get("state")}, "code": {"the-code"}}.Encode())
	if outcome != "ok" {
		t.Fatalf("outcome %q", outcome)
	}
	challenge := sha256.Sum256([]byte(f.exchange.Get("code_verifier")))
	if f.exchange.Get("code") != "the-code" || f.exchange.Get("client_secret") != "client-secret" ||
		f.exchange.Get("redirect_uri") != f.google.RedirectURL ||
		base64.RawURLEncoding.EncodeToString(challenge[:]) != query.Get("code_challenge") {
		t.Fatalf("token exchange did not prove PKCE or client: %v", f.exchange)
	}
	session := cookieNamed(response, sessionCookie)
	if session == nil || !session.HttpOnly || !session.Secure || session.SameSite != http.SameSiteStrictMode ||
		session.Path != "/" || session.MaxAge != int(sessionLifetime/time.Second) {
		t.Fatalf("unsafe session cookie %+v", session)
	}
	if cleared := cookieNamed(response, signInCookie); cleared == nil || cleared.MaxAge >= 0 {
		t.Fatalf("sign-in cookie not cleared: %+v", cleared)
	}
	state := f.serve("GET", "/operator/auth/session", []*http.Cookie{session}, nil)
	if state.Body.String() != `{"email":"owner@example.com","google":true,"role":"owner","subject":"110169484474386276334"}` || state.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("session state %s", state.Body)
	}
	owner := f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil)
	if owner.Code != 200 || owner.Body.String() != `{"role":"owner"}` {
		t.Fatalf("session owner status %d %s", owner.Code, owner.Body)
	}
}

func TestGoogleSignInSurvivesRevisionSwitchAndRollback(t *testing.T) {
	before := newGoogleFixture(t)
	after := newGoogleFixture(t)
	rollback := newGoogleFixture(t)
	for _, revision := range []*googleFixture{before, after, rollback} {
		revision.google.Subjects = map[string]string{"owner@example.com": before.subject}
	}

	cookie, authorization := before.start()
	after.claims = before.claims
	callback := url.Values{"state": {authorization.Get("state")}, "code": {"code"}}
	response, outcome := after.callback(cookie, callback.Encode())
	session := cookieNamed(response, sessionCookie)
	if outcome != "ok" || session == nil || after.calls != 1 || before.calls != 0 {
		t.Fatalf("new revision did not complete the pending sign-in: %q", outcome)
	}
	status := rollback.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil)
	if status.Code != http.StatusOK || status.Body.String() != `{"role":"owner"}` {
		t.Fatalf("rolled-back revision rejected the session: %d %s", status.Code, status.Body)
	}

	cookie, authorization = before.start()
	after.claims = before.claims
	callback.Set("state", "unrelated-state")
	response, outcome = after.callback(cookie, callback.Encode())
	if outcome != "expired" || after.calls != 1 || cookieNamed(response, sessionCookie) != nil {
		t.Fatalf("cross-revision callback did not reject unrelated state: %q", outcome)
	}
	callback.Set("state", authorization.Get("state"))
	after.claims["email"] = "unlisted@example.com"
	response, outcome = after.callback(cookie, callback.Encode())
	if outcome != "refused" || after.calls != 2 || cookieNamed(response, sessionCookie) != nil {
		t.Fatalf("cross-revision callback did not refuse an unlisted identity: %q", outcome)
	}
}

func TestGoogleSignInRefusesUnlistedAndInvalidCallbacks(t *testing.T) {
	tests := []struct {
		name, want string
		change     func(f *googleFixture, cookie **http.Cookie, query url.Values)
	}{
		{"unlisted account", "refused", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["email"] = "other@example.com" }},
		{"state mismatch", "expired", func(_ *googleFixture, _ **http.Cookie, query url.Values) { query.Set("state", "forged") }},
		{"missing sign-in cookie", "expired", func(_ *googleFixture, cookie **http.Cookie, _ url.Values) { *cookie = nil }},
		{"tampered sign-in cookie", "expired", func(_ *googleFixture, cookie **http.Cookie, _ url.Values) {
			(*cookie).Value = "x" + (*cookie).Value
		}},
		{"expired sign-in", "expired", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.now = f.now.Add(signInLifetime) }},
		{"provider error", "cancelled", func(_ *googleFixture, _ **http.Cookie, query url.Values) {
			query.Del("code")
			query.Set("error", "access_denied")
		}},
		{"nonce mismatch", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["nonce"] = "replayed" }},
		{"wrong audience", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["aud"] = "other-client" }},
		{"wrong issuer", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["iss"] = "https://evil.example" }},
		{"expired token", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["exp"] = f.now.Unix() }},
		{"unverified email", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["email_verified"] = false }},
		{"missing subject", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { delete(f.claims, "sub") }},
		{"subject with separator", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["sub"] = "1\nforged" }},
		{"overlong subject", "failed", func(f *googleFixture, _ **http.Cookie, _ url.Values) { f.claims["sub"] = strings.Repeat("1", 256) }},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f := newGoogleFixture(t)
			cookie, authorization := f.start()
			query := url.Values{"state": {authorization.Get("state")}, "code": {"code"}}
			tt.change(f, &cookie, query)
			response, outcome := f.callback(cookie, query.Encode())
			if outcome != tt.want {
				t.Fatalf("outcome %q, want %q", outcome, tt.want)
			}
			if session := cookieNamed(response, sessionCookie); session != nil {
				t.Fatalf("refused sign-in issued a session: %+v", session)
			}
			if tt.want == "expired" && f.calls != 0 {
				t.Fatal("token endpoint called without a validated state")
			}
		})
	}
}

func TestGoogleSessionValidationAndBearerPrecedence(t *testing.T) {
	f := newGoogleFixture(t)
	session := f.signIn()
	status := func(cookie *http.Cookie, headers map[string]string) int {
		var cookies []*http.Cookie
		if cookie != nil {
			cookies = append(cookies, cookie)
		}
		return f.serve("GET", "/v1/owner/status", cookies, headers).Code
	}
	if code := status(nil, nil); code != 401 {
		t.Fatalf("no session: %d", code)
	}
	// Any Authorization header keeps machine authentication; the cookie never upgrades it.
	if code := status(session, map[string]string{"Authorization": "Bearer " + f.handler.Runner}); code != 403 {
		t.Fatalf("runner bearer with owner session: %d", code)
	}
	if code := status(session, map[string]string{"Authorization": "Basic x"}); code != 401 {
		t.Fatalf("malformed Authorization with owner session: %d", code)
	}
	tampered := *session
	tampered.Value = strings.Replace(session.Value, ".", "A.", 1)
	if code := status(&tampered, nil); code != 401 {
		t.Fatalf("tampered session: %d", code)
	}
	f.handler.Google = &GoogleSignIn{ClientID: f.google.ClientID, RedirectURL: f.google.RedirectURL,
		Allowed: f.google.Allowed, SessionSecret: []byte(strings.Repeat("t", 32)), Now: f.google.Now}
	if code := status(session, nil); code != 401 {
		t.Fatalf("rotated secret kept session: %d", code)
	}
	f.handler.Google = f.google
	f.google.Allowed = map[string]bool{"second@example.com": true}
	if code := status(session, nil); code != 401 {
		t.Fatalf("removed allowlist entry kept session: %d", code)
	}
	f.google.Allowed = map[string]bool{"owner@example.com": true}
	f.now = f.now.Add(sessionLifetime)
	if code := status(session, nil); code != 401 {
		t.Fatalf("expired session: %d", code)
	}
	f.handler.Google = nil
	f.now = f.now.Add(-sessionLifetime)
	if code := status(session, nil); code != 401 {
		t.Fatalf("disabled sign-in kept session: %d", code)
	}
	for _, path := range []string{"/operator/auth/google/start", "/operator/auth/google/callback"} {
		if code := f.serve("GET", path, nil, nil).Code; code != 404 {
			t.Fatalf("%s while disabled: %d", path, code)
		}
	}
	if body := f.serve("GET", "/operator/auth/session", nil, nil).Body.String(); body != `{"email":null,"google":false,"role":null,"subject":null}` {
		t.Fatalf("disabled session state %s", body)
	}
}

// A viewer session reads the board but every owner, runner and writer route refuses it,
// and the role follows the current allowlists rather than the cookie.
func TestGoogleViewerSessionIsBoardReadOnly(t *testing.T) {
	f := newGoogleFixture(t)
	f.google.Allowed = map[string]bool{"second@example.com": true}
	f.google.Viewers = map[string]bool{"owner@example.com": true}
	session := f.signIn()
	state := f.serve("GET", "/operator/auth/session", []*http.Cookie{session}, nil)
	if state.Body.String() != `{"email":"owner@example.com","google":true,"role":"viewer","subject":"110169484474386276334"}` {
		t.Fatalf("viewer session state %s", state.Body)
	}
	owner := f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil)
	if owner.Code != 403 || !strings.Contains(owner.Body.String(), "Read-only viewer access") {
		t.Fatalf("viewer owner status %d %s", owner.Code, owner.Body)
	}
	authorize := func(method, path string) (bool, string) {
		target, _ := match(path, method)
		request := httptest.NewRequest(method, "https://phalanx.example"+path, nil)
		request.AddCookie(session)
		request.Header.Set("Origin", "https://phalanx.example")
		request.Header.Set("Sec-Fetch-Site", "same-origin")
		q := requestState{route: target}
		response := httptest.NewRecorder()
		allowed := f.handler.authorize(response, request, &q, false)
		return allowed, q.role
	}
	id := strings.Repeat("a", 32)
	for _, read := range []string{"/v1/operator/executions", "/v1/operator/overview", "/v1/flags",
		"/v1/captains", "/v1/items/" + id + "/executions/" + id + "/report"} {
		if allowed, role := authorize("GET", read); !allowed || role != "viewer" {
			t.Errorf("viewer read %s: allowed %v role %q", read, allowed, role)
		}
	}
	for _, write := range []struct{ method, path string }{
		{"POST", "/v1/items"}, {"POST", "/operator/api/items"}, {"PUT", "/operator/api/dispatch/settings"},
		{"PUT", "/operator/api/issue-scout/settings"}, {"POST", "/v1/items/" + id + "/executions/" + id + "/cancel"},
		{"POST", "/v1/items/" + id + "/executions/" + id + "/reply"}, {"GET", "/v1/owner/inbox"},
		{"GET", "/v1/items/" + id}, {"GET", "/operator/api/repositories"},
	} {
		if allowed, _ := authorize(write.method, write.path); allowed {
			t.Errorf("viewer allowed %s %s", write.method, write.path)
		}
	}
	// Promoting the email to the owner list upgrades the same session; removing it ends it.
	f.google.Allowed["owner@example.com"] = true
	if code := f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil).Code; code != 200 {
		t.Fatalf("promoted viewer owner status %d", code)
	}
	delete(f.google.Allowed, "owner@example.com")
	f.google.Viewers = nil
	if code := f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil).Code; code != 401 {
		t.Fatalf("removed viewer kept session: %d", code)
	}
}

func TestGoogleSessionsAreBoundToTheProviderSubject(t *testing.T) {
	f := newGoogleFixture(t)
	status := func(session *http.Cookie) int {
		return f.serve("GET", "/v1/owner/status", []*http.Cookie{session}, nil).Code
	}
	first := f.signIn()
	if code := status(first); code != 200 {
		t.Fatalf("bound session: %d", code)
	}
	// A different Google account now holding the same verified email is refused.
	original := f.subject
	f.subject = "209876543210987654321"
	cookie, query := f.start()
	response, outcome := f.callback(cookie, url.Values{"state": {query.Get("state")}, "code": {"code"}}.Encode())
	if outcome != "refused" || cookieNamed(response, sessionCookie) != nil {
		t.Fatalf("changed subject for the same email: outcome %q", outcome)
	}
	if code := status(first); code != 200 {
		t.Fatalf("original session after refused takeover: %d", code)
	}
	// After a restart the first verified subject binds again; sessions minted for
	// another subject of the same email are then rejected.
	f.google.subjects = nil
	second := f.signIn()
	if code := status(second); code != 200 {
		t.Fatalf("new subject after restart: %d", code)
	}
	if code := status(first); code != 401 {
		t.Fatalf("session whose subject changed for the same email: %d", code)
	}
	// A valid session presented first after a restart rebinds its own subject.
	f.google.subjects = nil
	if code := status(first); code != 200 {
		t.Fatalf("valid session after restart: %d", code)
	}
	if code := status(second); code != 401 {
		t.Fatalf("other subject after session rebind: %d", code)
	}
	f.subject = original
	if outcome := func() string {
		cookie, query := f.start()
		_, outcome := f.callback(cookie, url.Values{"state": {query.Get("state")}, "code": {"code"}}.Encode())
		return outcome
	}(); outcome != "ok" {
		t.Fatalf("bound subject sign-in: %q", outcome)
	}
}

// A configured pin holds on every instance and across restarts, unlike first-seen binding.
func TestGooglePinnedSubjectRefusesOtherAccountsForTheEmail(t *testing.T) {
	f := newGoogleFixture(t)
	pinned := f.subject
	f.google.Subjects = map[string]string{"owner@example.com": pinned}
	f.subject = "209876543210987654321"
	cookie, query := f.start()
	response, outcome := f.callback(cookie, url.Values{"state": {query.Get("state")}, "code": {"code"}}.Encode())
	if outcome != "refused" || cookieNamed(response, sessionCookie) != nil {
		t.Fatalf("unpinned subject on a fresh process: outcome %q", outcome)
	}
	f.google.Subjects = nil
	other := f.signIn()
	f.google.Subjects = map[string]string{"owner@example.com": pinned}
	f.google.subjects = nil
	if code := f.serve("GET", "/v1/owner/status", []*http.Cookie{other}, nil).Code; code != 401 {
		t.Fatalf("session for an unpinned subject: %d", code)
	}
	f.subject = pinned
	if code := f.serve("GET", "/v1/owner/status", []*http.Cookie{f.signIn()}, nil).Code; code != 200 {
		t.Fatalf("pinned subject session: %d", code)
	}
}

func TestGoogleSessionWritesAndSignOutRequireSameOrigin(t *testing.T) {
	target, _ := match("/v1/items/"+strings.Repeat("a", 32)+"/executions/"+strings.Repeat("a", 32)+"/cancel", "POST")
	for _, tt := range []struct {
		origin, site, want string
	}{
		{"", "", "Browser session writes require a same-origin request"},
		{"https://evil.example", "", "Browser session writes require a same-origin request"},
		{"https://phalanx.example", "cross-site", "Browser session writes require a same-origin request"},
		{"https://phalanx.example", "same-origin", ""},
	} {
		request := httptest.NewRequest("POST", "https://phalanx.example/v1/items", nil)
		if tt.origin != "" {
			request.Header.Set("Origin", tt.origin)
		}
		if tt.site != "" {
			request.Header.Set("Sec-Fetch-Site", tt.site)
		}
		q := requestState{route: target, role: "owner", session: true}
		if got := q.refusal(request); got != tt.want {
			t.Errorf("origin %q site %q: refusal %q, want %q", tt.origin, tt.site, got, tt.want)
		}
		q.session = false
		if got := q.refusal(request); got != "" {
			t.Errorf("bearer owner write refused: %q", got)
		}
	}
	f := newGoogleFixture(t)
	session := f.signIn()
	if code := f.serve("POST", "/operator/auth/signout", []*http.Cookie{session}, map[string]string{"Origin": "https://evil.example"}).Code; code != 403 {
		t.Fatalf("cross-site sign-out: %d", code)
	}
	response := f.serve("POST", "/operator/auth/signout", []*http.Cookie{session}, map[string]string{"Origin": "https://phalanx.example"})
	if cleared := cookieNamed(response, sessionCookie); response.Code != 204 || cleared == nil || cleared.MaxAge >= 0 || !cleared.Secure || !cleared.HttpOnly {
		t.Fatalf("sign-out %d cookie %+v", response.Code, cleared)
	}
}

// Cloud Run terminates TLS and forwards plain HTTP; without trusted proxy headers the
// server sees http while the browser Origin is the configured https public origin.
func TestGoogleSessionAcceptsConfiguredPublicOriginBehindProxy(t *testing.T) {
	f := newGoogleFixture(t)
	session := f.signIn()
	proxied := func(path, origin string) *http.Request {
		request := httptest.NewRequest("POST", "http://phalanx.example"+path, nil)
		request.AddCookie(session)
		request.Header.Set("Origin", origin)
		request.Header.Set("Sec-Fetch-Site", "same-origin")
		request.Header.Set("X-Forwarded-Proto", "https")
		return request
	}
	cancel := "/v1/items/" + strings.Repeat("a", 32) + "/executions/" + strings.Repeat("a", 32) + "/cancel"
	target, _ := match(cancel, "POST")
	for origin, allowed := range map[string]bool{"https://phalanx.example": true,
		"https://evil.example": false, "http://evil.example": false, "https://phalanx.example:8443": false} {
		q := requestState{route: target}
		response := httptest.NewRecorder()
		if got := f.handler.authorize(response, proxied(cancel, origin), &q, false); got != allowed || !q.session {
			t.Errorf("session write from %q: authorized %v session %v (%d %s)", origin, got, q.session, response.Code, response.Body)
		}
		response = httptest.NewRecorder()
		f.handler.ServeHTTP(response, proxied("/operator/auth/signout", origin))
		if want := map[bool]int{true: 204, false: 403}[allowed]; response.Code != want {
			t.Errorf("sign-out from %q: %d, want %d", origin, response.Code, want)
		}
	}
	f.google.RedirectURL = "https://PHALANX.example:443/operator/auth/google/callback"
	if got := f.google.publicOrigin(); got != "https://phalanx.example" {
		t.Errorf("normalized public origin %q", got)
	}
	// Without Google sign-in configured there is no public origin to accept.
	f.handler.Google = nil
	response := httptest.NewRecorder()
	f.handler.ServeHTTP(response, proxied("/operator/auth/signout", "https://phalanx.example"))
	if response.Code != 403 {
		t.Errorf("unconfigured server accepted proxied https sign-out: %d", response.Code)
	}
}

// A custom domain fronts the service while its run.app URL keeps serving: sign-in started
// on another host moves to the public origin, so the callback finds its sign-in cookie.
func TestGoogleStartMovesToThePublicOrigin(t *testing.T) {
	f := newGoogleFixture(t)
	start := func(target string) *httptest.ResponseRecorder {
		response := httptest.NewRecorder()
		f.handler.ServeHTTP(response, httptest.NewRequest("GET", target, nil))
		return response
	}
	response := start("https://phalanx-abc-ue.a.run.app/operator/auth/google/start")
	if response.Code != http.StatusFound || cookieNamed(response, signInCookie) != nil ||
		response.Header().Get("Location") != "https://phalanx.example/operator/auth/google/start?canonical=1" {
		t.Fatalf("other host: %d %q", response.Code, response.Header().Get("Location"))
	}
	// A proxy that rewrites Host must not loop: the marked request signs in where it lands.
	for _, target := range []string{"https://PHALANX.example/operator/auth/google/start",
		"http://internal:8080/operator/auth/google/start?canonical=1"} {
		response = start(target)
		location, _ := url.Parse(response.Header().Get("Location"))
		if response.Code != http.StatusFound || cookieNamed(response, signInCookie) == nil ||
			location.Host != "accounts.example" {
			t.Errorf("%s: %d %q", target, response.Code, location)
		}
	}
}
