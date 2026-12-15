package application

import (
	"encoding/json"

	"github.com/caltseng/phalanx/server/internal/storage"
)

type cancellationDetails struct {
	Reason       string   `json:"reason"`
	Category     string   `json:"reason_category"`
	GroupReason  string   `json:"group_reason"`
	SupersededBy []string `json:"superseded_by"`
}

func operatorCancellations(tx storage.Tx, rows []storage.OperatorRow) (map[string]*cancellation, error) {
	result := map[string]*cancellation{}
	requested := map[string]bool{}
	var ids []string
	for _, row := range rows {
		if row.CancellationJSON == nil {
			continue
		}
		var details cancellationDetails
		if err := json.Unmarshal([]byte(*row.CancellationJSON), &details); err != nil {
			return nil, err
		}
		out := &cancellation{Reason: reasonText(details.Reason, 16000), Category: details.Category,
			GroupReason: reasonText(details.GroupReason, 16000)}
		seen := map[string]bool{row.ItemID: true}
		for _, id := range details.SupersededBy {
			if seen[id] {
				continue
			}
			seen[id] = true
			out.SupersededBy = append(out.SupersededBy, operatorReplacement{ItemID: id})
			if !requested[id] {
				requested[id] = true
				ids = append(ids, id)
			}
		}
		result[row.ID] = out
	}
	if len(ids) == 0 {
		return result, nil
	}
	items, err := tx.OperatorItemTitles(ids)
	if err != nil {
		return nil, err
	}
	titles := make(map[string]string, len(items))
	for _, item := range items {
		titles[item.ItemID] = itemTitle(item.DisplayTitle, textValue(item.Goal))
	}
	for _, out := range result {
		for i := range out.SupersededBy {
			link := &out.SupersededBy[i]
			title, ok := titles[link.ItemID]
			if !ok {
				return nil, storage.ErrNotFound
			}
			link.Title = title
		}
	}
	return result, nil
}
