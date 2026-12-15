package application

import (
	"encoding/json"
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/storage"
)

var legacyExplicitReplacement = regexp.MustCompile(`(?i)^superseded by (?:item )?([0-9a-f]{32}(?:, (?:item )?[0-9a-f]{32})*)(?:\.|$)`)
var legacyDuplicate = regexp.MustCompile(`^Verified never-launched (?:duplicate of owner-admitted|narrower duplicate absorbed by owner-admitted final adoption) ?([0-9a-f]{32})[,;]`)
var legacyRestructure = regexp.MustCompile(`^Superseded before launch by ([^:\r\n]+) \(chat [0-9a-f]{8}\): replaced by ([^.\r\n]+)\. All acceptance criteria carried forward\.$`)
var legacyShortTarget = regexp.MustCompile(`(?:^|\s|\()([0-9a-f]{8})\)?$`)
var legacyFullID = regexp.MustCompile(`^[0-9a-f]{32}$`)

func legacyCancellationTargets(tx storage.Tx, reason string) (string, []string, error) {
	if match := legacyExplicitReplacement.FindStringSubmatch(reason); match != nil {
		ids := strings.Split(strings.ToLower(match[1]), ", ")
		for i, id := range ids {
			ids[i] = strings.TrimPrefix(id, "item ")
		}
		return "", ids, nil
	}
	match := legacyRestructure.FindStringSubmatch(reason)
	if match == nil {
		return "", nil, nil
	}
	// In the historical template, IDs at the ends of comma-separated
	// replacement descriptions mark targets. A trailing dependency note does not.
	descriptions, _, _ := strings.Cut(match[2], ", now after ")
	var ids []string
	for _, description := range strings.Split(descriptions, ", ") {
		target := legacyShortTarget.FindStringSubmatch(description)
		if target == nil {
			continue
		}
		prefix := target[1]
		candidates, err := tx.ItemIDRange(prefix+strings.Repeat("0", 24), prefix+strings.Repeat("f", 24))
		if err != nil {
			return "", nil, err
		}
		if len(candidates) == 1 && legacyFullID.MatchString(candidates[0]) {
			ids = append(ids, candidates[0])
		}
	}
	return match[1], ids, nil
}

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
	legacyCategory := "superseded"
	out := &cancellation{Reason: reasonText(details.Reason, 16000), Category: details.Category}
	if legacy {
		// Redact before extracting IDs, but keep the historical clause delimiters.
		safeReason := displayedSecret.ReplaceAllStringFunc(details.Reason, func(span string) string {
			prefix := displayedSecret.FindStringSubmatch(span)[1]
			punctuation := span[len(strings.TrimRight(span, ".,;")):]
			return prefix + "[redacted]" + punctuation
		})
		if duplicate := legacyDuplicate.FindStringSubmatch(safeReason); duplicate != nil {
			legacyCategory, ids = "duplicate", duplicate[1:]
		} else {
			var err error
			out.GroupReason, ids, err = legacyCancellationTargets(tx, safeReason)
			if err != nil {
				return nil, err
			}
			out.GroupReason = reasonText(out.GroupReason, 16000)
		}
	}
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
	if legacy && (len(out.SupersededBy) > 0 || out.GroupReason != "") {
		out.Category = legacyCategory
	}
	return out, nil
}
