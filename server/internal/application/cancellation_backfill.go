package application

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

var legacyExplicitReplacement = regexp.MustCompile(`(?i)^superseded by (?:item )?([0-9a-f]{32}(?:, (?:item )?[0-9a-f]{32})*)(?:\.|$)`)
var legacyDuplicate = regexp.MustCompile(`^Verified never-launched (?:duplicate of owner-admitted|narrower duplicate absorbed by owner-admitted final adoption) ?([0-9a-f]{32})[,;]`)
var legacyRestructure = regexp.MustCompile(`^Superseded before launch by ([^:\r\n]+) \(chat [0-9a-f]{8}\): replaced by ([^.\r\n]+)\. All acceptance criteria carried forward\.$`)
var legacyShortTarget = regexp.MustCompile(`(?:^|\s|\()([0-9a-f]{8})\)?$`)
var legacyFullID = regexp.MustCompile(`^[0-9a-f]{32}$`)

func legacyCancellationTargets(tx storage.Tx, reason string) (category, group string, ids []string, err error) {
	// Redact before extracting IDs, but keep the historical clause delimiters.
	reason = redactReason(reason, true)
	if match := legacyDuplicate.FindStringSubmatch(reason); match != nil {
		return "duplicate", "", match[1:], nil
	}
	if match := legacyExplicitReplacement.FindStringSubmatch(reason); match != nil {
		ids = strings.Split(strings.ToLower(match[1]), ", ")
		for i, id := range ids {
			ids[i] = strings.TrimPrefix(id, "item ")
		}
		return "superseded", "", ids, nil
	}
	match := legacyRestructure.FindStringSubmatch(reason)
	if match == nil {
		return "", "", nil, nil
	}
	// A trailing dependency note is not a replacement description.
	descriptions, _, _ := strings.Cut(match[2], ", now after ")
	for _, description := range strings.Split(descriptions, ", ") {
		target := legacyShortTarget.FindStringSubmatch(description)
		if target == nil {
			continue
		}
		prefix := target[1]
		candidates, err := tx.ItemIDRange(prefix+strings.Repeat("0", 24), prefix+strings.Repeat("f", 24))
		if err != nil {
			return "", "", nil, err
		}
		if len(candidates) == 1 && legacyFullID.MatchString(candidates[0]) {
			ids = append(ids, candidates[0])
		}
	}
	return "superseded", match[1], ids, nil
}

func normalizeCancellation(tx storage.Tx, event storage.CancellationEvent) error {
	var details cancellationDetails
	if err := json.Unmarshal([]byte(event.Details), &details); err != nil {
		return err
	}
	if details.Category != "" || details.GroupReason != "" || len(details.SupersededBy) != 0 {
		return nil
	}
	category, group, ids, err := legacyCancellationTargets(tx, details.Reason)
	if err != nil {
		return err
	}
	seen := map[string]bool{event.ItemID: true}
	replacements := ids[:0]
	for _, id := range ids {
		if seen[id] {
			continue
		}
		seen[id] = true
		if _, err := tx.Item(id); err == storage.ErrNotFound {
			continue
		} else if err != nil {
			return err
		}
		replacements = append(replacements, id)
	}
	if group == "" && len(replacements) == 0 {
		return nil
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal([]byte(event.Details), &fields); err != nil {
		return err
	}
	for name, value := range map[string]any{"reason_category": category, "group_reason": group, "superseded_by": replacements} {
		if name == "group_reason" && group == "" || name == "superseded_by" && len(replacements) == 0 {
			continue
		}
		encoded, err := json.Marshal(value)
		if err != nil {
			return err
		}
		fields[name] = encoded
	}
	encoded, err := json.Marshal(fields)
	if err != nil {
		return err
	}
	return tx.BackfillCancellation(event, string(encoded))
}

func backfillCancellations(tx storage.Tx) error {
	// This internal receipt commits with the data updates and travels with imports
	// and restores. A restart cannot repeatedly classify reason-only cancellations.
	const scope, key = "data-upgrade", "cancellation-metadata-v1"
	if _, err := tx.Receipt(scope, key); err != storage.ErrNotFound {
		return err
	}
	const batchSize = 100
	var after storage.CancellationEvent
	for {
		// Read details as stored: PostgreSQL JSON extraction can reject valid
		// escapes in an unrelated field before Go gets to classify the event.
		events, err := tx.CancellationEvents(after, batchSize)
		if err != nil {
			return err
		}
		for _, event := range events {
			if err := normalizeCancellation(tx, event); err != nil {
				return fmt.Errorf("normalize stored cancellation %s/%d: %w", event.ExecutionID, event.Version, err)
			}
		}
		if len(events) < batchSize {
			break
		}
		after = events[len(events)-1]
	}
	return tx.SaveReceipt(scope, key, contract.Digest(key), "{}")
}
