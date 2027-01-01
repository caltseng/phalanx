package application

import "testing"

func TestClaudeCodeSessionsAreNativeButUnlinked(t *testing.T) {
	const id = "0123abcd-0123-4567-89ab-0123456789ab"
	key := parseSessionReference("claude-code://sessions/" + id)
	if key != (sessionKey{claudeCodeRuntime, id}) || !key.native() {
		t.Fatalf("Claude Code reference must scope a native identity: %+v", key)
	}
	if bare := recordedSessionKey(id, claudeCodeRuntime); bare != key {
		t.Fatalf("A bare ID recorded for a Claude Code writer must match its reference: %+v", bare)
	}
	for _, link := range []SessionLink{
		sessionTarget("claude-code://sessions/"+id, "", "", "present", false),
		sessionTarget(id, claudeCodeRuntime, id, "", false),
		sessionTarget("", claudeCodeRuntime, id, "", false),
	} {
		if link.URL != nil || link.Reason != "recorded session; no openable app link was reported" {
			t.Fatalf("A transcript ID alone has no openable link: %+v", link)
		}
	}
	if link := sessionTarget("ghapp://sessions/"+id, "", "", "", false); link.URL == nil {
		t.Fatalf("Linkable runtimes keep their native links: %+v", link)
	}
}

func TestClaudeDesktopAppLinkOpensTheWriterWithoutChangingItsIdentity(t *testing.T) {
	const id, app = "0123abcd-0123-4567-89ab-0123456789ab", "local_9cb3eae0-8566-4525-8f92-806e164170a3"
	const url = "claude://claude.ai/epitaxy/" + app
	if link := sessionTarget(url, claudeCodeRuntime, id, "present", true); link.URL == nil || *link.URL != url {
		t.Fatalf("The app link must open the confirmed writer: %+v", link)
	}
	if link := sessionTarget(url, claudeCodeRuntime, id, "deleted", true); link.URL != nil {
		t.Fatalf("A deleted session has nothing to open: %+v", link)
	}
	for _, reference := range []string{
		"claude://claude.ai/epitaxy/" + id, "claude://example.com/epitaxy/" + app,
		url + "?prompt=x", "claude://claude.ai/../" + app, "claude://user@claude.ai/" + app,
	} {
		if link := sessionTarget(reference, claudeCodeRuntime, id, "", true); link.URL != nil {
			t.Fatalf("%s is not a session link the app reports: %+v", reference, link)
		}
	}
	if link := sessionTarget(url, codexRuntime, id, "", true); link.URL != nil {
		t.Fatalf("Another runtime cannot claim a Claude app link: %+v", link)
	}
}
