package application

import (
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
)

const branchSlugLimit = 40

var (
	branchSlugSeparator = regexp.MustCompile(`[^A-Za-z0-9]+`)
	branchItemPattern   = regexp.MustCompile(`^[0-9a-f]{32}--([a-z0-9]+(?:-[a-z0-9]+)*)$`)
)

// Freeze the slug at intake so edits and retries cannot change branch identity.
func branchItemID(id, goal string) string {
	slug := strings.Trim(strings.ToLower(branchSlugSeparator.ReplaceAllString(goal, "-")), "-")
	if len(slug) > branchSlugLimit {
		slug = strings.TrimRight(slug[:branchSlugLimit], "-")
	}
	if slug == "" {
		slug = "work-item"
	}
	return id + "--" + slug
}

func itemBranch(itemID string) string {
	digest := contract.Digest(itemID)
	if parts := branchItemPattern.FindStringSubmatch(itemID); parts != nil && len(parts[1]) <= branchSlugLimit {
		return "phalanx/" + parts[1] + "-" + digest[:12]
	}
	return "phalanx/" + digest
}
