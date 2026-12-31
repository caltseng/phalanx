package application

import (
	"slices"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type openDependent struct {
	id    string
	row   storage.Execution
	state State
}

func openDependents(tx storage.Tx, upstream string) ([]openDependent, error) {
	var result []openDependent
	for cursor := ""; ; {
		ids, err := tx.DependentItems(upstream, cursor, refreshBatchSize)
		if err != nil {
			return nil, err
		}
		for _, id := range ids {
			row, err := tx.CurrentExecution(id)
			if err == storage.ErrNotFound {
				continue
			}
			if err != nil {
				return nil, err
			}
			state, err := readState(row.State)
			if err != nil {
				return nil, err
			}
			if !Terminal(state.Status) {
				result = append(result, openDependent{id, row, state})
			}
		}
		if len(ids) < refreshBatchSize {
			return result, nil
		}
		cursor = ids[len(ids)-1]
	}
}

func (a *App) disposeDependents(tx storage.Tx, upstream string, request contract.Cancellation, details map[string]any) error {
	dependents, err := openDependents(tx, upstream)
	if err != nil || len(dependents) == 0 {
		return err
	}
	if request.CascadeCancel {
		details["cascade_cancel"] = true
		return a.cascadeCancellation(tx, upstream, dependents, request.Reason)
	}
	if !request.DropDependentEdges && len(request.SupersededBy) == 0 {
		ids := make([]string, 0, len(dependents))
		for _, dependent := range dependents {
			ids = append(ids, dependent.id)
		}
		return &Conflict{"Cancellation would strand dependents: " + strings.Join(ids, ", ") +
			". Choose drop_dependent_edges, superseded_by, or cascade_cancel."}
	}
	if request.DropDependentEdges {
		details["drop_dependent_edges"] = true
	}
	for _, id := range request.SupersededBy {
		dependsOnSource, err := tx.Cycle(id, upstream)
		if err != nil {
			return err
		}
		if dependsOnSource {
			return &Conflict{"Replacement " + id + " depends on the item being cancelled"}
		}
	}
	for _, dependent := range dependents {
		if err := a.rewriteCancelledEdge(tx, dependent, upstream, request.SupersededBy); err != nil {
			return err
		}
	}
	return nil
}

func (a *App) cascadeCancellation(tx storage.Tx, upstream string, queue []openDependent, reason string) error {
	seen := map[string]bool{upstream: true}
	for len(queue) > 0 {
		dependent := queue[0]
		queue = queue[1:]
		if seen[dependent.id] {
			continue
		}
		seen[dependent.id] = true
		children, err := openDependents(tx, dependent.id)
		if err != nil {
			return err
		}
		queue = append(queue, children...)
		if dependent.state.Stopping != nil || dependent.state.PendingOutput != nil {
			continue
		}
		details := map[string]any{"reason": reason, "cascade_from": upstream}
		if _, err := a.applyRequestedStop(tx, dependent.id, dependent.row, dependent.state, Cancel, details); err != nil {
			if conflict, ok := err.(*Conflict); ok {
				return &Conflict{"Cannot cascade-cancel dependent " + dependent.id + ": " + conflict.Error()}
			}
			return err
		}
	}
	return nil
}

func (a *App) rewriteCancelledEdge(tx storage.Tx, dependent openDependent, upstream string, replacements []string) error {
	if dependent.state.Stopping != nil || dependent.state.PendingOutput != nil {
		return &Conflict{"Cannot rewrite dependencies for " + dependent.id + " while a stop or final output is pending; wait for it to settle or cascade-cancel"}
	}
	if len(replacements) > 0 && dependent.state.Status != Queued {
		return &Conflict{"Cannot retarget dependent " + dependent.id + " after it has left the dependency gate; drop the edge or resolve the dependent first"}
	}
	before, err := tx.Links(dependent.id)
	if err != nil {
		return err
	}
	after := make([]contract.Prerequisite, 0, len(before)+len(replacements))
	existing := map[string]string{}
	var milestone string
	for _, link := range before {
		if link.UpstreamID == upstream {
			milestone = link.Milestone
			continue
		}
		existing[link.UpstreamID] = link.Milestone
		after = append(after, contract.Prerequisite{UpstreamID: link.UpstreamID, Milestone: link.Milestone})
	}
	for _, id := range replacements {
		if other := existing[id]; other != "" {
			if other != milestone {
				return &Conflict{"Dependent " + dependent.id + " already requires replacement " + id + " at a different milestone"}
			}
			continue
		}
		after = append(after, contract.Prerequisite{UpstreamID: id, Milestone: milestone})
	}
	if len(after) > contract.MaxPrerequisites {
		return &Conflict{"Replacement would exceed the prerequisite limit for dependent " + dependent.id}
	}
	if err := replaceDependencies(tx, dependent.id, after); err != nil {
		return err
	}
	if len(replacements) > 0 {
		waits, err := unmetDependencies(tx, dependent.id)
		if err != nil {
			return err
		}
		for _, wait := range waits {
			id := wait.UpstreamID
			if !slices.Contains(replacements, id) {
				continue
			}
			if wait.Stranded {
				return &Conflict{"Replacement " + id + " cannot satisfy dependent " + dependent.id + ": " + wait.Reason}
			}
			if wait.Milestone == "report" {
				continue
			}
			row, err := tx.CurrentExecution(id)
			if err != nil {
				return err
			}
			state, err := readState(row.State)
			if err != nil {
				return err
			}
			if state.PublicationMode == DraftMode && state.Status != Completed {
				return &Conflict{"Draft-only replacement " + id + " cannot satisfy " + wait.Milestone + " for dependent " + dependent.id}
			}
		}
	}
	audit, err := contract.Canonical(map[string]any{"before": map[string]any{"dependencies": before},
		"after": map[string]any{"dependencies": after}, "cancelled_prerequisite": upstream})
	if err != nil {
		return err
	}
	now := a.Clock()
	if err := tx.AppendAuditEvent(dependent.row, "steer", audit, timestamp(now)); err != nil {
		return err
	}
	return refreshWait(tx, dependent.id, dependent.row.ID, now.UnixMilli())
}
