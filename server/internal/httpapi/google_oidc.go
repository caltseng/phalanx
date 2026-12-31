package httpapi

import (
	"context"
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"math/big"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	googleCertsURL = "https://www.googleapis.com/oauth2/v3/certs"
	// Google rotates signing keys daily and publishes each well before use.
	googleKeysDefaultAge = 5 * time.Minute
	googleKeysMaxAge     = 24 * time.Hour
	// A token with an unknown key ID forces at most one refetch per interval.
	googleKeysRefetch = 30 * time.Second
	oidcClockSkew     = time.Minute
	oidcMaxLifetime   = time.Hour + oidcClockSkew
	oidcMaxToken      = 8 << 10
)

var errOIDC = errors.New("invalid OIDC token")

// GoogleKeys caches Google's published RS256 ID-token signing keys and
// refetches them on expiry or an unknown key ID. It fails closed: an expired
// cache that cannot be refreshed verifies nothing.
type GoogleKeys struct {
	URL    string // empty uses Google's published JWKS
	Client *http.Client
	Now    func() time.Time

	mu        sync.Mutex
	keys      map[string]*rsa.PublicKey
	expires   time.Time
	refreshed time.Time
}

func (k *GoogleKeys) now() time.Time {
	if k.Now != nil {
		return k.Now()
	}
	return time.Now()
}

func (k *GoogleKeys) key(ctx context.Context, id string) (*rsa.PublicKey, error) {
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.now()
	fresh := now.Before(k.expires)
	if key := k.keys[id]; key != nil && fresh {
		return key, nil
	}
	if fresh && now.Sub(k.refreshed) < googleKeysRefetch {
		return nil, errors.New("unknown OIDC signing key")
	}
	keys, age, err := k.fetch(ctx)
	if err != nil {
		k.refreshed = now
		if !fresh {
			k.keys = nil // Never verify with keys that could not be refreshed.
		}
		return nil, err
	}
	k.keys, k.refreshed, k.expires = keys, now, now.Add(age)
	if key := keys[id]; key != nil {
		return key, nil
	}
	return nil, errors.New("unknown OIDC signing key")
}

func (k *GoogleKeys) fetch(ctx context.Context) (map[string]*rsa.PublicKey, time.Duration, error) {
	endpoint := k.URL
	if endpoint == "" {
		endpoint = googleCertsURL
	}
	client := k.Client
	if client == nil {
		client = &http.Client{Timeout: 5 * time.Second}
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, 0, err
	}
	response, err := client.Do(request)
	if err != nil {
		return nil, 0, errors.New("OIDC signing keys unreachable")
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 1<<20))
	if err != nil || response.StatusCode != http.StatusOK {
		return nil, 0, errors.New("OIDC signing keys returned HTTP " + strconv.Itoa(response.StatusCode))
	}
	var set struct {
		Keys []struct {
			ID        string `json:"kid"`
			Type      string `json:"kty"`
			Algorithm string `json:"alg"`
			Use       string `json:"use"`
			N         string `json:"n"`
			E         string `json:"e"`
		} `json:"keys"`
	}
	if err := json.Unmarshal(data, &set); err != nil {
		return nil, 0, errors.New("invalid OIDC signing keys")
	}
	keys := map[string]*rsa.PublicKey{}
	for _, entry := range set.Keys {
		if entry.ID == "" || entry.Type != "RSA" || (entry.Algorithm != "" && entry.Algorithm != "RS256") ||
			(entry.Use != "" && entry.Use != "sig") {
			continue
		}
		n, errN := base64.RawURLEncoding.DecodeString(entry.N)
		e, errE := base64.RawURLEncoding.DecodeString(entry.E)
		if errN != nil || errE != nil || len(n) < 256 || len(e) == 0 || len(e) > 4 {
			continue
		}
		exponent := new(big.Int).SetBytes(e)
		if exponent.Int64() < 3 || exponent.Bit(0) == 0 {
			continue
		}
		keys[entry.ID] = &rsa.PublicKey{N: new(big.Int).SetBytes(n), E: int(exponent.Int64())}
	}
	if len(keys) == 0 {
		return nil, 0, errors.New("no usable OIDC signing keys")
	}
	return keys, cacheAge(response.Header.Get("Cache-Control")), nil
}

func cacheAge(control string) time.Duration {
	for _, directive := range strings.Split(control, ",") {
		name, value, _ := strings.Cut(strings.TrimSpace(directive), "=")
		if strings.EqualFold(name, "max-age") {
			if seconds, err := strconv.ParseInt(value, 10, 64); err == nil && seconds > 0 {
				return min(time.Duration(seconds)*time.Second, googleKeysMaxAge)
			}
		}
	}
	return googleKeysDefaultAge
}

// GoogleIdentity pins one service account by verified email and Google subject.
type GoogleIdentity struct{ Email, Subject string }

type oidcClaims struct {
	Issuer        string          `json:"iss"`
	Audience      json.RawMessage `json:"aud"`
	Expires       json.Number     `json:"exp"`
	IssuedAt      json.Number     `json:"iat"`
	NotBefore     json.Number     `json:"nbf"`
	Subject       string          `json:"sub"`
	Email         string          `json:"email"`
	EmailVerified any             `json:"email_verified"`
}

func numericTime(value json.Number, required bool) (time.Time, bool) {
	if value == "" {
		return time.Time{}, !required
	}
	seconds, err := value.Int64()
	if err != nil || seconds <= 0 {
		return time.Time{}, false
	}
	return time.Unix(seconds, 0), true
}

// verify checks a Google-signed RS256 ID token for exactly audience and returns
// the matching pinned identity's index. Any other token, including owner, runner,
// writer and access tokens, fails.
func (k *GoogleKeys) verify(ctx context.Context, token, audience string, identities ...GoogleIdentity) (int, error) {
	if len(token) > oidcMaxToken || audience == "" {
		return -1, errOIDC
	}
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return -1, errOIDC
	}
	headerJSON, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return -1, errOIDC
	}
	var header struct {
		Algorithm string          `json:"alg"`
		KeyID     string          `json:"kid"`
		Critical  json.RawMessage `json:"crit"`
	}
	if json.Unmarshal(headerJSON, &header) != nil || header.Algorithm != "RS256" || header.KeyID == "" || header.Critical != nil {
		return -1, errOIDC
	}
	signature, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return -1, errOIDC
	}
	key, err := k.key(ctx, header.KeyID)
	if err != nil {
		return -1, err
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if rsa.VerifyPKCS1v15(key, crypto.SHA256, digest[:], signature) != nil {
		return -1, errOIDC
	}
	payload, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return -1, errOIDC
	}
	decoder := json.NewDecoder(strings.NewReader(string(payload)))
	decoder.UseNumber()
	var claims oidcClaims
	if decoder.Decode(&claims) != nil {
		return -1, errOIDC
	}
	var single string
	if json.Unmarshal(claims.Audience, &single) != nil {
		var list []string
		if json.Unmarshal(claims.Audience, &list) != nil || len(list) != 1 {
			return -1, errOIDC
		}
		single = list[0]
	}
	now := k.now()
	expires, okExp := numericTime(claims.Expires, true)
	issued, okIat := numericTime(claims.IssuedAt, true)
	notBefore, okNbf := numericTime(claims.NotBefore, false)
	switch {
	case claims.Issuer != googleIssuer && claims.Issuer != "accounts.google.com":
		return -1, errOIDC
	case single != audience:
		return -1, errOIDC
	case !okExp || !okIat || !okNbf || !now.Before(expires) || issued.After(now.Add(oidcClockSkew)) ||
		notBefore.After(now.Add(oidcClockSkew)) || expires.Sub(issued) > oidcMaxLifetime:
		return -1, errOIDC
	case claims.EmailVerified != true && claims.EmailVerified != "true":
		return -1, errOIDC
	}
	for index, identity := range identities {
		if identity.Subject == claims.Subject && strings.EqualFold(identity.Email, claims.Email) {
			return index, nil
		}
	}
	return -1, errOIDC
}
