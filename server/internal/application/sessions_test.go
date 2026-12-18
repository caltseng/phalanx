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
		if link.URL != nil || link.Reason != "recorded session; this runtime has no openable session link" {
			t.Fatalf("Claude Code has no session URL scheme to link: %+v", link)
		}
	}
	if link := sessionTarget("ghapp://sessions/"+id, "", "", "", false); link.URL == nil {
		t.Fatalf("Linkable runtimes keep their native links: %+v", link)
	}
}
