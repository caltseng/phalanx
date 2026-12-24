package application

import (
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
)

const branchSlugLimit = contract.BranchSlugLimit

var branchSlugSeparator = regexp.MustCompile(`[^A-Za-z0-9]+`)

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
	if slug := contract.ReadableItemSlug(itemID); slug != "" {
		return "phalanx/" + slug + "-" + digest[:12]
	}
	return "phalanx/" + digest
}
