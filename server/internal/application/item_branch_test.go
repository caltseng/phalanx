package application

import (
	"strings"
	"testing"

	"github.com/caltseng/phalanx/server/internal/contract"
)

func TestItemBranch(t *testing.T) {
	id := strings.Repeat("a", 32)
	for _, test := range []struct{ goal, slug string }{
		{"  Raised / ANSWER..@{win}\\LOCK ", "raised-answer-win-lock"},
		{"\u2603 \u2603", "work-item"},
		{strings.Repeat("a", 39) + " more", strings.Repeat("a", 39)},
	} {
		item := branchItemID(id, test.goal)
		want := "phalanx/" + test.slug + "-" + contract.Digest(item)[:12]
		if got := itemBranch(item); got != want {
			t.Errorf("itemBranch(%q) = %q, want %q", item, got, want)
		}
	}
	if got := itemBranch(id); got != "phalanx/"+contract.Digest(id) {
		t.Errorf("legacy branch changed to %q", got)
	}
}
