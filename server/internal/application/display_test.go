package application

import (
	"strings"
	"testing"
)

func TestWriterSessionName(t *testing.T) {
	for _, tt := range []struct{ goal, want string }{
		{"\n\t", "Phalanx task [phx]"},
		{"# Fix\u202ewriter recovery. More detail", "Fix writer recovery. [phx]"},
		{"Give newly created Phalanx worker sessions concise human-readable names", "Phalanx worker sessions concise\u2026 [phx]"},
		{strings.Repeat("\u4fee", 100), strings.Repeat("\u4fee", 33) + "\u2026 [phx]"},
		{"Fix ghp_example token=example", "Fix [redacted] [redacted] [phx]"},
		{`token="example"ghp_example`, "[redacted][redacted] [phx]"},
		{"Fix Bearer example", "Fix [redacted] [phx]"},
		{"Fix https://user:example@example.test", "Fix [redacted] [phx]"},
		{"Fix https://example.test\u00a0Bearer example", "Fix [redacted] [redacted] [phx]"},
	} {
		if got := writerSessionName(tt.goal); got != tt.want {
			t.Errorf("writerSessionName(%q) = %q; want %q", tt.goal, got, tt.want)
		}
	}
}
