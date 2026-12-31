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
		if Terminal(state.Status) || state.Stopping != nil || state.PendingOutput != nil {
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

// operatorDependencyTitles loads display titles for every prerequisite on a page in one query.
func operatorDependencyTitles(tx storage.Tx, rows []storage.OperatorRow) (map[string]string, error) {
	titles := map[string]string{}
	var ids []string
	seen := map[string]bool{}
	for _, row := range rows {
		upstream, err := blockingItems(row.DependencyWait)
		if err != nil {
			return nil, err
		}
		for _, id := range upstream {
			if !seen[id] {
				seen[id] = true
				ids = append(ids, id)
			}
		}
	}
	if len(ids) == 0 {
		return titles, nil
	}
	items, err := tx.OperatorItemTitles(ids)
	if err != nil {
		return nil, err
	}
	for _, item := range items {
		titles[item.ItemID] = itemTitle(item.DisplayTitle, textValue(item.Goal))
	}
	return titles, nil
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

func operatorDependencies(wait *string, titles map[string]string) ([]operatorDependency, error) {
	result := []operatorDependency{}
	if wait == nil {
		return result, nil
	}
	var links []unmet
	if err := json.Unmarshal([]byte(*wait), &links); err != nil {
		return nil, err
	}
	for _, link := range links {
		title := strings.TrimSpace(titles[link.UpstreamID])
		if title == "" {
			title = "item " + link.UpstreamID[:min(8, len(link.UpstreamID))]
		}
		phrase := milestonePhrase(link.Milestone)
		// Standard waits restate the milestone; anything else is a problem worth keeping visible.
		if link.Reason != "" && !strings.HasPrefix(link.Reason, "Waiting for prerequisite") {
			phrase += " (" + link.Reason + ")"
		}
		result = append(result, operatorDependency{link.UpstreamID, title, link.Milestone, phrase, link.Reason})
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
