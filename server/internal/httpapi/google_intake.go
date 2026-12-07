package httpapi

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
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
	googleTokenInfoURL = "https://oauth2.googleapis.com/tokeninfo"
	intakeGrantTTL     = 5 * time.Minute
	intakeRefusalTTL   = time.Minute
	intakeCacheLimit   = 1024
	intakeTokenLimit   = 4096
)

var (
	errIntakeInvalid     = errors.New("invalid Google access token")
	errIntakeRefused     = errors.New("Google account not authorized for intake")
	errIntakeUnavailable = errors.New("Google token verification unavailable")
)

// GoogleIntake accepts Google OAuth access tokens as Authorization bearer tokens for the
// intake-only role (for example from a ChatGPT custom MCP plugin). Each token is verified with
// Google's tokeninfo endpoint; it must be issued to ClientID and carry a verified,
// allowlisted email. It never applies to routes outside the intake scope.
type GoogleIntake struct {
	ClientID string
	// Allowed holds lower-case verified email addresses that may file and answer work.
	Allowed map[string]bool
	// Subjects optionally pins allowlisted emails to their Google subject.
	Subjects map[string]string
	// Endpoint and clock overrides are for tests only.
	TokenInfoURL string
	Client       *http.Client
	Now          func() time.Time

	mu    sync.Mutex
	cache map[[32]byte]intakeGrant
}

// intakeGrant is a cached verification keyed by the token's SHA-256, never the token.
type intakeGrant struct {
	email, subject string
	err            error
	until          time.Time
}

func (g *GoogleIntake) now() time.Time {
	if g.Now != nil {
		return g.Now()
	}
	return time.Now()
}

// verify returns the allowlisted email for a Google access token, or errIntakeInvalid,
// errIntakeRefused or errIntakeUnavailable.
func (g *GoogleIntake) verify(ctx context.Context, token string) (string, error) {
	if token == "" || len(token) > intakeTokenLimit || strings.ContainsAny(token, " \t\r\n") {
		return "", errIntakeInvalid
	}
	key := sha256.Sum256([]byte(token))
	now := g.now()
	g.mu.Lock()
	grant, cached := g.cache[key]
	g.mu.Unlock()
	if !cached || !now.Before(grant.until) {
		var expires time.Time
		grant.email, grant.subject, expires, grant.err = g.tokenInfo(ctx, token)
		if grant.err == errIntakeUnavailable {
			return "", grant.err
		}
		if grant.err == nil {
			grant.until = now.Add(intakeGrantTTL)
			if expires.Before(grant.until) {
				grant.until = expires
			}
		} else {
			grant.until = now.Add(intakeRefusalTTL)
		}
		g.store(key, grant, now)
	}
	if grant.err != nil {
		return "", grant.err
	}
	// The allowlist and pins are rechecked on every use, including cache hits.
	if !g.Allowed[grant.email] {
		return "", errIntakeRefused
	}
	if pinned, ok := g.Subjects[grant.email]; ok && subtle.ConstantTimeCompare([]byte(pinned), []byte(grant.subject)) != 1 {
		return "", errIntakeRefused
	}
	return grant.email, nil
}

func (g *GoogleIntake) store(key [32]byte, grant intakeGrant, now time.Time) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.cache == nil {
		g.cache = map[[32]byte]intakeGrant{}
	}
	if len(g.cache) >= intakeCacheLimit {
		for k, v := range g.cache {
			if !now.Before(v.until) {
				delete(g.cache, k)
			}
		}
		if len(g.cache) >= intakeCacheLimit {
			clear(g.cache)
		}
	}
	g.cache[key] = grant
}

// tokenInfo asks Google to introspect the access token over TLS. The token travels in the
// POST body so it never appears in a URL.
func (g *GoogleIntake) tokenInfo(ctx context.Context, token string) (string, string, time.Time, error) {
	endpoint := g.TokenInfoURL
	if endpoint == "" {
		endpoint = googleTokenInfoURL
	}
	client := g.Client
	if client == nil {
		client = &http.Client{Timeout: 5 * time.Second}
	}
	request, err := http.NewRequestWithContext(ctx, "POST", endpoint, strings.NewReader(url.Values{"access_token": {token}}.Encode()))
	if err != nil {
		return "", "", time.Time{}, errIntakeUnavailable
	}
	request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	request.Header.Set("Accept", "application/json")
	response, err := client.Do(request)
	if err != nil {
		return "", "", time.Time{}, errIntakeUnavailable
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 1<<16))
	switch {
	case err != nil || response.StatusCode >= 500 || response.StatusCode == http.StatusTooManyRequests:
		return "", "", time.Time{}, errIntakeUnavailable
	case response.StatusCode != 200:
		// Google answers 400 for unknown, revoked and expired tokens.
		return "", "", time.Time{}, errIntakeInvalid
	}
	var info struct {
		Audience      string `json:"aud"`
		Party         string `json:"azp"`
		Subject       string `json:"sub"`
		Email         string `json:"email"`
		EmailVerified any    `json:"email_verified"`
		Expires       any    `json:"exp"`
	}
	if json.Unmarshal(data, &info) != nil {
		return "", "", time.Time{}, errIntakeUnavailable
	}
	expires, ok := unixSeconds(info.Expires)
	switch {
	case !ok || !g.now().Before(expires):
		return "", "", time.Time{}, errIntakeInvalid
	case info.Audience != g.ClientID || (info.Party != "" && info.Party != g.ClientID):
		return "", "", time.Time{}, errIntakeInvalid
	case !ValidSubject(info.Subject) || info.Email == "":
		return "", "", time.Time{}, errIntakeRefused
	case info.EmailVerified != true && info.EmailVerified != "true":
		return "", "", time.Time{}, errIntakeRefused
	}
	return strings.ToLower(info.Email), info.Subject, expires, nil
}

// unixSeconds reads tokeninfo's exp, which Google encodes as a decimal string.
func unixSeconds(value any) (time.Time, bool) {
	var seconds int64
	var err error
	switch value := value.(type) {
	case string:
		seconds, err = strconv.ParseInt(value, 10, 64)
	case float64:
		seconds = int64(value)
	default:
		return time.Time{}, false
	}
	return time.Unix(seconds, 0), err == nil && seconds > 0
}

// bearerToken returns the Authorization bearer credential, or "".
func bearerToken(r *http.Request) string {
	scheme, token, found := strings.Cut(r.Header.Get("Authorization"), " ")
	if !found || !strings.EqualFold(scheme, "bearer") {
		return ""
	}
	return token
}
