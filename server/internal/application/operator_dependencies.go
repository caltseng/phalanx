package application

import (
	"encoding/json"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// operatorDependency is one persisted dependency wait entry, described for people.
type operatorDependency struct {
	ItemID    string `json:"item_id"`
	Title     string `json:"title"`
	Milestone string `json:"milestone"`
	Phrase    string `json:"phrase"`
	Reason    string `json:"reason"`
	// Chain follows this prerequisite's own unmet prerequisites to the root blocker, starting with itself.
	Chain []operatorChainLink `json:"chain"`
}

func operatorStrandedDependencies(tx storage.Tx, rows []storage.OperatorRow) (map[string][]unmet, error) {
	ids := make([]string, 0, len(rows))
	for _, row := range rows {
		ids = append(ids, row.ItemID)
	}
	byItem, err := tx.DependenciesByItem(ids)
	if err != nil {
		return nil, err
	}
	result := map[string][]unmet{}
	for _, row := range rows {
		if len(byItem[row.ItemID]) == 0 {
			continue
		}
		state, err := readState([]byte(row.StateJSON))
		if err != nil {
			return nil, err
		}
		if state.Status != Queued || state.Stopping != nil || state.PendingOutput != nil {
			continue
		}
		_, waits, err := resolveLinks(tx, byItem[row.ItemID])
		if err != nil {
			return nil, err
		}
		for _, wait := range waits {
			if wait.Stranded {
				result[row.ItemID] = append(result[row.ItemID], wait)
			}
		}
	}
	return result, nil
}

type operatorChainLink struct {
	ItemID string  `json:"item_id"`
	Title  string  `json:"title"`
	PRURL  *string `json:"pr_url"`
}

// operatorUpstream is a prerequisite item's title and its current execution's own blockers.
type operatorUpstream struct {
	Title    string
	PRURL    *string
	Upstream []string
}

const (
	missingPrerequisite = "an unavailable prerequisite"
	blockerChainDepth   = 8
)

// operatorDependencyTitles loads every prerequisite on a page and their transitive blockers, one level per query.
func operatorDependencyTitles(tx storage.Tx, rows []storage.OperatorRow) (map[string]operatorUpstream, error) {
	result := map[string]operatorUpstream{}
	var pending []string
	seen := map[string]bool{}
	queue := func(ids []string) {
		for _, id := range ids {
			if !seen[id] {
				seen[id] = true
				pending = append(pending, id)
			}
		}
	}
	for _, row := range rows {
		upstream, err := blockingItems(row.DependencyWait)
		if err != nil {
			return nil, err
		}
		queue(upstream)
	}
	for depth := 0; depth < blockerChainDepth && len(pending) > 0; depth++ {
		items, err := tx.OperatorItemTitles(pending)
		if err != nil {
			return nil, err
		}
		pending = nil
		for _, item := range items {
			upstream, err := blockingItems(item.DependencyWait)
			if err != nil {
				return nil, err
			}
			result[item.ItemID] = operatorUpstream{fullTitle(item.DisplayTitle, textValue(item.Goal)), item.PRURL, upstream}
			queue(upstream)
		}
	}
	return result, nil
}

// fullTitle is the display title, else the goal's first sentence without truncation.
func fullTitle(display *string, goal string) string {
	if present(display) {
		return strings.TrimSpace(*display)
	}
	return shortTitle(goal, len(goal)+1)
}

func milestonePhrase(milestone string) string {
	switch milestone {
	case "checked_in":
		return "to merge"
	case "ready_for_check_in":
		return "to be ready for check-in"
	case "report":
		return "to store its report"
	case "":
		return "to reach its milestone"
	}
	return "to reach " + strings.ReplaceAll(milestone, "_", " ")
}

// blockerChain follows each upstream's first unmet prerequisite until one is not blocked.
func blockerChain(id string, titles map[string]operatorUpstream) []operatorChainLink {
	chain := []operatorChainLink{}
	visited := map[string]bool{}
	for len(chain) < blockerChainDepth && !visited[id] {
		visited[id] = true
		upstream, known := titles[id]
		title := upstream.Title
		if !known || title == "" {
			title = missingPrerequisite
		}
		chain = append(chain, operatorChainLink{id, title, upstream.PRURL})
		if len(upstream.Upstream) == 0 {
			break
		}
		id = upstream.Upstream[0]
	}
	return chain
}

func operatorDependencies(wait *string, titles map[string]operatorUpstream) ([]operatorDependency, error) {
	result := []operatorDependency{}
	if wait == nil {
		return result, nil
	}
	var links []unmet
	if err := json.Unmarshal([]byte(*wait), &links); err != nil {
		return nil, err
	}
	for _, link := range links {
		chain := blockerChain(link.UpstreamID, titles)
		phrase := milestonePhrase(link.Milestone)
		// Standard waits restate the milestone; anything else is a problem worth keeping visible.
		if link.Reason != "" && !strings.HasPrefix(link.Reason, "Waiting for prerequisite") {
			phrase += " (" + link.Reason + ")"
		}
		result = append(result, operatorDependency{link.UpstreamID, chain[0].Title, link.Milestone, phrase, link.Reason, chain})
	}
	return result, nil
}

func dependencyWaitText(dependencies []operatorDependency) string {
	pieces := make([]string, 0, len(dependencies))
	for _, dependency := range dependencies {
		pieces = append(pieces, dependency.Title+" "+dependency.Phrase)
	}
	return "Waiting for " + strings.Join(pieces, "; ")
}
