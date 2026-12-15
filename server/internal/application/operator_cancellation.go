package application

import (
	"encoding/json"
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

var legacyReplacementClause = regexp.MustCompile(`(?i)\bsuperseded by\b[^.\r\n]*`)
var legacyItemID = regexp.MustCompile(`\b[0-9a-f]{32}\b`)

func cancellationSummary(tx storage.Tx, row storage.OperatorRow) (*cancellation, error) {
	if row.CancellationJSON == nil {
		return nil, nil
	}
	var details struct {
		Reason       string   `json:"reason"`
		Category     string   `json:"reason_category"`
		SupersededBy []string `json:"superseded_by"`
	}
	if err := json.Unmarshal([]byte(*row.CancellationJSON), &details); err != nil {
		return nil, err
	}
	ids := details.SupersededBy
	legacy := details.Category == ""
	if legacy {
		// Read old cancellation intent without rewriting history or inferring IDs from unrelated clauses.
		ids = legacyItemID.FindAllString(legacyReplacementClause.FindString(details.Reason), 32)
	}
	out := &cancellation{Reason: details.Reason, Category: details.Category}
	seen := map[string]bool{row.ItemID: true}
	for _, id := range ids {
		if seen[id] {
			continue
		}
		seen[id] = true
		item, err := tx.Item(id)
		if err == storage.ErrNotFound && legacy {
			continue
		}
		if err != nil {
			return nil, err
		}
		display, err := tx.Title(id)
		if err != nil {
			return nil, err
		}
		var title string
		if present(display.Title) {
			title = *display.Title
		} else {
			var request struct {
				Goal string `json:"goal"`
			}
			if err := json.Unmarshal([]byte(item.Request), &request); err != nil {
				return nil, err
			}
			title = shortTitle(strings.TrimSpace(request.Goal), 80)
		}
		out.SupersededBy = append(out.SupersededBy, operatorReplacement{id, title})
	}
	if legacy && len(out.SupersededBy) > 0 {
		out.Category = "superseded"
	}
	return out, nil
}
