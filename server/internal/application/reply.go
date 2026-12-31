package application

import (
	"context"
	"encoding/json"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

func (a *App) Reply(ctx context.Context, itemID, executionID string, request contract.Reply, key string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "reply:"+itemID+":"+executionID, &key, request, func() (any, error) {
			row, state, err := checkCurrent(tx, itemID, executionID, request.ExpectedVersion)
			if err != nil {
				return nil, err
			}
			if state.Status != WaitingForInput {
				return nil, &Conflict{"No input wait is active"}
			}
			waiting, err := tx.InputWaitDetails(executionID, row.Version)
			if err != nil {
				return nil, err
			}
			var details struct {
				Question json.RawMessage `json:"question"`
			}
			if err := json.Unmarshal([]byte(waiting), &details); err != nil {
				return nil, err
			}
			event := map[string]any{
				"answer": request.Answer, "answered_by": request.AnsweredBy,
				"wait_version": row.Version, "question": details.Question,
			}
			if request.Actor != "" {
				event["actor"] = request.Actor
			}
			view, err := a.apply(tx, itemID, row, state, ReplyEvent, event, DecisionOptions{}, nil, nil)
			if err != nil {
				return nil, err
			}
			return view, nil
		})
		return err
	})
	return result, err
}
