package application

import (
	"net"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"unicode"
)

const (
	copilotAppRuntime = "copilot-app"
	claudeCodeRuntime = "claude-code"
	codexRuntime      = "codex"
)

var nativeID = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)

// The Claude desktop app reports this link for its own session ID, which differs from the transcript ID.
var claudeAppLink = regexp.MustCompile(`^claude://claude\.ai/(?:[A-Za-z0-9_-]+/)*local_[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$`)
var ipvFutureHost = regexp.MustCompile(`^v[0-9A-Fa-f]+\..+$`)

// Linkable prefixes are URL schemes the runtime opens; others only scope native identities.
var nativePrefixes = []struct {
	runtime, prefix string
	linkable        bool
}{
	{copilotAppRuntime, "ghapp://sessions/", true},
	{codexRuntime, "codex://threads/", true},
	{claudeCodeRuntime, "claude-code://sessions/", false},
}

func normalizeSessionID(id string) string {
	if nativeID.MatchString(id) {
		return strings.ToLower(id)
	}
	return id
}

type sessionKey struct{ runtime, id string }

func (key sessionKey) native() bool {
	return key.runtime != "" && nativeID.MatchString(key.id)
}

func unlinkable(runtime string) bool {
	for _, known := range nativePrefixes {
		if known.runtime == runtime {
			return !known.linkable
		}
	}
	return false
}

func parseSessionReference(reference string) sessionKey {
	for _, known := range nativePrefixes {
		if suffix, found := strings.CutPrefix(reference, known.prefix); found {
			if nativeID.MatchString(suffix) {
				return sessionKey{known.runtime, suffix}
			}
			return sessionKey{known.runtime, reference}
		}
	}
	return sessionKey{id: reference}
}

func recordedSessionKey(reference, runtime string) sessionKey {
	key := parseSessionReference(reference)
	if runtime != "" {
		key.runtime = runtime
	}
	key.id = normalizeSessionID(key.id)
	return key
}

// Each entry retains all identities from one report. Do not follow claims transitively.
type sessionAliasIndex map[string][][]string

func (index sessionAliasIndex) add(session observedSession) {
	names := append([]string{session.ID}, session.Aliases...)
	ids := make([]string, 0, len(names))
	seen := map[string]bool{}
	for _, name := range names {
		id := recordedSessionKey(name, "").id
		if !seen[id] {
			ids = append(ids, id)
			seen[id] = true
		}
	}
	for _, id := range ids {
		index[id] = append(index[id], ids)
	}
}

type SessionLink struct {
	URL    *string `json:"url"`
	Reason string  `json:"reason"`
}

func sessionTarget(reference, runtime, identity, availability string, explicitURL bool) SessionLink {
	if availability == "missing" || availability == "deleted" {
		return SessionLink{Reason: "session " + availability}
	}
	prefix := ""
	for _, known := range nativePrefixes {
		if known.runtime == runtime && known.linkable {
			prefix = known.prefix
		}
	}
	var target *string
	if reference != "" {
		key := recordedSessionKey(reference, "")
		if key.native() && !unlinkable(key.runtime) && (prefix == "" || strings.HasPrefix(reference, prefix)) &&
			(identity == "" || normalizeSessionID(identity) == key.id) {
			target = &reference
		} else if runtime == claudeCodeRuntime && claudeAppLink.MatchString(reference) {
			target = &reference
		} else if strings.HasPrefix(reference, "https://") && !strings.ContainsRune(reference, '\\') {
			space := false
			for _, r := range reference {
				space = space || unicode.IsSpace(r) || r >= 0x1c && r <= 0x1f
			}
			if !space {
				parsed, err := url.Parse(reference)
				if err == nil && parsed.Hostname() != "" {
					valid := true
					if parsed.User != nil {
						password, _ := parsed.User.Password()
						valid = parsed.User.Username() == "" && password == ""
					}
					if port := parsed.Port(); port != "" {
						number, err := strconv.Atoi(port)
						valid = valid && err == nil && number >= 0 && number <= 65535
					}
					if strings.HasPrefix(parsed.Host, "[") {
						host := parsed.Hostname()
						valid = valid && (net.ParseIP(host) != nil || ipvFutureHost.MatchString(host))
					}
					if valid {
						target = &reference
					}
				}
			}
		} else if !explicitURL && prefix != "" && nativeID.MatchString(reference) &&
			(identity == "" || normalizeSessionID(identity) == key.id) {
			value := prefix + reference
			target = &value
		}
	} else if prefix != "" && nativeID.MatchString(identity) {
		value := prefix + identity
		target = &value
	}
	reason := "session unavailable: host or identity unknown, or invalid link"
	if target == nil && (unlinkable(runtime) || unlinkable(recordedSessionKey(reference, "").runtime)) {
		reason = "recorded session; no openable app link was reported"
	}
	if target != nil {
		reason = "recorded session; existence unverified"
		if availability == "present" {
			reason = "session last reported present"
		}
	}
	return SessionLink{URL: target, Reason: reason}
}
