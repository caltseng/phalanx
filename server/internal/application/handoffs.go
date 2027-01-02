package application

import (
	"context"
	"encoding/json"
	"sort"
	"strings"
	"time"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

const (
	// ownerHandoffAction marks a handoff in the item timeline. Captains cannot record it themselves.
	ownerHandoffAction = "owner_handoff"
	// shiftHandoffScope receipts mark a source registration the owner ended by handing its shift on.
	shiftHandoffScope = "captain-transfer"
	// writerLauncherScope receipts keep who launched a writer that moved when its Captain was retired.
	writerLauncherScope = "writer-launcher"
)

// itemHandoff is the owner's latest decision about which Captain runs one execution. WriterID is its
// newest writer, possibly ended, and SourceCaptainID is the Captain that launched that writer.
type itemHandoff struct {
	ID                   string  `json:"id"`
	Actor                string  `json:"actor"`
	HandedOffAt          string  `json:"handed_off_at"`
	SourceCaptainID      *string `json:"source_captain_id"`
	DestinationCaptainID string  `json:"destination_captain_id"`
	WriterID             *string `json:"writer_id"`
	Reason               string  `json:"reason"`
}

// handoffView lets a receiving Captain verify the owner's decision without exposing an account email.
type handoffView struct {
	ID                   string  `json:"id"`
	AuthenticatedBy      string  `json:"authenticated_by"`
	HandedOffAt          string  `json:"handed_off_at"`
	SourceCaptainID      *string `json:"source_captain_id"`
	DestinationCaptainID string  `json:"destination_captain_id"`
	WriterID             *string `json:"writer_id"`
	Reason               string  `json:"reason"`
}

func (handoff itemHandoff) view() *handoffView {
	authenticated := "owner token"
	if strings.HasPrefix(handoff.Actor, "google:") {
		authenticated = "owner Google session"
	}
	return &handoffView{handoff.ID, authenticated, handoff.HandedOffAt, handoff.SourceCaptainID,
		handoff.DestinationCaptainID, handoff.WriterID, handoff.Reason}
}

func currentHandoff(tx storage.Tx, executionID string) (*itemHandoff, error) {
	receipt, err := tx.Receipt(storage.ItemHandoffScope, executionID)
	if err == storage.ErrNotFound {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var handoff itemHandoff
	return &handoff, json.Unmarshal([]byte(receipt.Response), &handoff)
}

func openHandoffs(tx storage.Tx) (map[string]itemHandoff, error) {
	records, err := tx.OpenItemHandoffs()
	if err != nil {
		return nil, err
	}
	result := make(map[string]itemHandoff, len(records))
	for id, record := range records {
		var handoff itemHandoff
		if err := json.Unmarshal([]byte(record), &handoff); err != nil {
			return nil, err
		}
		result[id] = handoff
	}
	return result, nil
}

func captainCoordinating(row storage.Captain, now time.Time) (bool, error) {
	gone, err := captainGone(row)
	return row.State == "active" && now.Before(gone), err
}

// requireHandoffCaptain keeps other Captains off work the owner handed to a live Captain. The
// assignment lapses when that Captain ends its shift or goes stale, so recovery is unchanged, and a
// Captain that recovered the item meanwhile keeps its own writer if the first one comes back.
func requireHandoffCaptain(tx storage.Tx, executionID, captainID string, now time.Time) error {
	handoff, err := currentHandoff(tx, executionID)
	if err != nil || handoff == nil || handoff.DestinationCaptainID == captainID {
		return err
	}
	assigned, err := tx.Captain(handoff.DestinationCaptainID)
	if err != nil {
		return err
	}
	coordinating, err := captainCoordinating(assigned, now)
	if err != nil || !coordinating {
		return err
	}
	writer, err := tx.OpenWriterRecord(executionID)
	if err == nil && (writer == nil || writer.CaptainID != captainID) {
		return &Conflict{"The owner handed this item to Captain " + assigned.ID + "; only that Captain acts on it while live"}
	}
	return err
}

type handoffTarget struct {
	itemID    string
	execution storage.Execution
	writer    *storage.WriterRecord
	source    *string
}

type handoffWriter struct {
	ID        string  `json:"id"`
	Runtime   string  `json:"runtime"`
	State     string  `json:"state"`
	SessionID *string `json:"session_id"`
}

type handedItem struct {
	ItemID          string         `json:"item_id"`
	ExecutionID     string         `json:"execution_id"`
	Version         int64          `json:"version"`
	SourceCaptainID *string        `json:"source_captain_id"`
	Writer          *handoffWriter `json:"writer"`
	Limits          []string       `json:"limits"`
}

type handoffReceipt struct {
	ID                   string       `json:"id"`
	Actor                string       `json:"actor"`
	HandedOffAt          string       `json:"handed_off_at"`
	SourceCaptainID      *string      `json:"source_captain_id"`
	DestinationCaptainID string       `json:"destination_captain_id"`
	DestinationRuntime   string       `json:"destination_runtime"`
	Reason               string       `json:"reason"`
	Items                []handedItem `json:"items"`
}

// Handoff moves chosen items, or a source Captain's whole shift, to a live Captain at the owner's
// request. It changes only who coordinates: writers, attempts, credentials, waits, questions, PRs
// and review records stay as they are, and a writer is replaced only through normal registration.
func (a *App) Handoff(ctx context.Context, request contract.Handoff, actor string, key *string) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		var err error
		result, err = replay(tx, "handoff", key, map[string]any{"actor": actor, "request": request}, func() (any, error) {
			now := a.Clock().UTC()
			destination, err := captainRow(tx, request.DestinationCaptainID)
			if err != nil {
				return nil, err
			}
			if coordinating, err := captainCoordinating(destination, now); err != nil {
				return nil, err
			} else if !coordinating {
				return nil, &Conflict{"Captain " + destination.ID + " is not live and active; choose a live Captain"}
			}
			// Handing over the predecessor's whole shift ends the trial instead.
			if !sameText(destination.ParentID, request.SourceCaptainID) {
				if err := requireOffTrial(tx, destination, now); err != nil {
					return nil, err
				}
			}
			targets, err := handoffTargets(tx, request)
			if err != nil {
				return nil, err
			}
			id, err := a.ID()
			if err != nil {
				return nil, err
			}
			pickup, err := captainPickup(destination)
			if err != nil {
				return nil, err
			}
			settings, err := tx.DispatchSettings(timestamp(now))
			if err != nil {
				return nil, err
			}
			receipt := handoffReceipt{ID: id, Actor: actor, HandedOffAt: timestamp(now),
				SourceCaptainID: request.SourceCaptainID, DestinationCaptainID: destination.ID,
				DestinationRuntime: pickup.runtime, Reason: request.Reason, Items: []handedItem{}}
			for _, target := range targets {
				item, err := a.handOver(tx, receipt, target, pickup, settings)
				if err != nil {
					return nil, err
				}
				receipt.Items = append(receipt.Items, item)
			}
			if request.SourceCaptainID != nil {
				if err := endHandedShift(tx, *request.SourceCaptainID, receipt); err != nil {
					return nil, err
				}
			}
			return receipt, nil
		})
		return err
	})
	return result, err
}

func handoffTargets(tx storage.Tx, request contract.Handoff) ([]handoffTarget, error) {
	items := request.ItemIDs
	if request.SourceCaptainID != nil {
		sourceID := *request.SourceCaptainID
		if sourceID == request.DestinationCaptainID {
			return nil, &Conflict{"Choose a different Captain to take over this shift"}
		}
		source, err := captainRow(tx, sourceID)
		if err != nil {
			return nil, err
		}
		if source.State == "ended" {
			return nil, &Conflict{"Captain " + sourceID + " has already ended; hand off its items by ID"}
		}
		if items, err = shiftItems(tx, sourceID); err != nil {
			return nil, err
		}
	}
	targets := make([]handoffTarget, 0, len(items))
	for _, itemID := range items {
		execution, err := tx.CurrentExecution(itemID)
		if err == storage.ErrNotFound {
			return nil, &Missing{"Work item " + itemID + " not found"}
		}
		if err != nil {
			return nil, err
		}
		state, err := readState(execution.State)
		if err != nil {
			return nil, err
		}
		if Terminal(state.Status) {
			return nil, &Conflict{"Work item " + itemID + " is already closed; nothing was handed off"}
		}
		target := handoffTarget{itemID: itemID, execution: execution, source: request.SourceCaptainID}
		if target.writer, err = tx.LatestWriterRecord(execution.ID); err != nil {
			return nil, err
		}
		if target.writer != nil {
			if target.source, err = writerLauncher(tx, execution.ID, target.writer.ID, target.writer.CaptainID); err != nil {
				return nil, err
			}
		}
		targets = append(targets, target)
	}
	return targets, nil
}

type launcherRecord struct {
	CaptainID string `json:"captain_id"`
}

// writerLauncher names the Captain that launched a writer, which has its worktree and can see its
// session, even after a handoff or a retirement moved the writer to captainID.
func writerLauncher(tx storage.Tx, executionID, writerID, captainID string) (*string, error) {
	handoff, err := currentHandoff(tx, executionID)
	if err != nil {
		return nil, err
	}
	if handoff != nil && sameText(handoff.WriterID, &writerID) {
		return handoff.SourceCaptainID, nil
	}
	receipt, err := tx.Receipt(writerLauncherScope, writerID)
	if err == storage.ErrNotFound {
		return &captainID, nil
	}
	if err != nil {
		return nil, err
	}
	var launcher launcherRecord
	return &launcher.CaptainID, json.Unmarshal([]byte(receipt.Response), &launcher)
}

// keepWriterLauncher records the launcher before a retirement moves the writer. The first record wins.
func keepWriterLauncher(tx storage.Tx, writer storage.OpenCaptainWriter, captainID string) error {
	launcher, err := writerLauncher(tx, writer.ExecutionID, writer.ID, captainID)
	if err != nil || launcher == nil {
		return err
	}
	if _, err := tx.Receipt(writerLauncherScope, writer.ID); err != storage.ErrNotFound {
		return err
	}
	body, err := contract.Canonical(launcherRecord{*launcher})
	if err != nil {
		return err
	}
	return tx.SaveReceipt(writerLauncherScope, writer.ID, contract.Digest(writer.ID), body)
}

// shiftItems lists the items a Captain coordinates: its open writers and work already handed to it.
func shiftItems(tx storage.Tx, captainID string) ([]string, error) {
	writers, err := tx.OpenCaptainWriters(captainID)
	if err != nil {
		return nil, err
	}
	items, seen := []string{}, map[string]bool{}
	for _, writer := range writers {
		items, seen[writer.ExecutionID] = append(items, writer.ItemID), true
	}
	handoffs, err := openHandoffs(tx)
	if err != nil {
		return nil, err
	}
	for executionID, handoff := range handoffs {
		if handoff.DestinationCaptainID != captainID || seen[executionID] {
			continue
		}
		// Another Captain that recovered the item keeps it.
		if writer, err := tx.OpenWriterRecord(executionID); err != nil {
			return nil, err
		} else if writer != nil {
			continue
		}
		itemID, err := tx.ExecutionItem(executionID)
		if err != nil {
			return nil, err
		}
		items = append(items, itemID)
	}
	sort.Strings(items)
	return items, nil
}

func (a *App) handOver(tx storage.Tx, receipt handoffReceipt, target handoffTarget,
	pickup parsedCaptainPickup, settings storage.DispatchSettings) (handedItem, error) {
	execution := target.execution
	result := handedItem{ItemID: target.itemID, ExecutionID: execution.ID, Version: execution.Version, SourceCaptainID: target.source}
	record := itemHandoff{ID: receipt.ID, Actor: receipt.Actor, HandedOffAt: receipt.HandedOffAt,
		SourceCaptainID: target.source, DestinationCaptainID: receipt.DestinationCaptainID, Reason: receipt.Reason}
	if writer := target.writer; writer != nil {
		record.WriterID = &writer.ID
	}
	if writer := target.writer; writer != nil && writer.EndedAt == nil {
		result.Writer = &handoffWriter{writer.ID, writer.Runtime, writer.State, writer.SessionID}
		if err := tx.AssignWriterCaptain(writer.ID, receipt.DestinationCaptainID); err != nil {
			return result, err
		}
	}
	body, err := contract.Canonical(record)
	if err != nil {
		return result, err
	}
	previous, err := tx.Receipt(storage.ItemHandoffScope, execution.ID)
	if err == storage.ErrNotFound {
		err = tx.SaveReceipt(storage.ItemHandoffScope, execution.ID, contract.Digest(execution.ID), body)
	} else if err == nil {
		err = tx.ReplaceReceiptResponse(storage.ItemHandoffScope, execution.ID, previous.Response, body)
	}
	if err != nil {
		return result, err
	}
	actionID, err := a.ID()
	if err != nil {
		return result, err
	}
	if err := tx.InsertCaptainAction(actionID, execution.ID, receipt.DestinationCaptainID, execution.Version,
		ownerHandoffAction, receipt.Reason, receipt.HandedOffAt); err != nil {
		return result, err
	}
	item, err := tx.Item(target.itemID)
	if err != nil {
		return result, err
	}
	result.Limits, err = handoffLimits(tx, item.RepositoryID, receipt.DestinationCaptainID, target, pickup, settings)
	return result, err
}

func endHandedShift(tx storage.Tx, sourceID string, receipt handoffReceipt) error {
	note := firstRunes("Owner handed this shift to Captain "+receipt.DestinationCaptainID+": "+receipt.Reason, 16000)
	if err := tx.EndCaptain(sourceID, note, receipt.HandedOffAt); err != nil {
		return err
	}
	if _, err := tx.ClearFlag("captain_stale", "", "", sourceID); err != nil {
		return err
	}
	body, err := contract.Canonical(receipt)
	if err != nil {
		return err
	}
	return tx.SaveReceipt(shiftHandoffScope, sourceID, contract.Digest(sourceID), body)
}

// handoffLimits names what the destination still cannot do for one item. A handoff grants none of it.
func handoffLimits(tx storage.Tx, repositoryID, destinationID string, target handoffTarget, pickup parsedCaptainPickup,
	settings storage.DispatchSettings) ([]string, error) {
	limits := []string{}
	if blocker, mapped := pickup.Repositories[repositoryID]; !mapped {
		limits = append(limits, "It cannot start a writer: repository "+repositoryID+" is not configured on its machine")
	} else if blocker != nil {
		limits = append(limits, "It cannot start a writer: "+*blocker)
	}
	if pickup.WorkspaceReadOnly {
		limits = append(limits, "It cannot start a writer: "+readOnlyPickup)
	}
	if pickup.LaunchBlocker != nil {
		limits = append(limits, "It cannot start a writer: "+*pickup.LaunchBlocker)
	}
	if settings.Paused {
		limits = append(limits, "It cannot start a writer while dispatch is paused")
	} else if pause := findPause(settings.PausedScopes, pickup.runtime, pickup.account, true); pause != nil {
		limits = append(limits, "It cannot start a writer: "+describePause(*pause))
	}
	writer := target.writer
	if writer == nil {
		return limits, nil
	}
	if writer.EndedAt == nil && writer.ConfirmedAt == nil {
		limits = append(limits, "The writer's launch is unconfirmed: its launching Captain must confirm the session or "+
			"prove that it never started before a replacement")
	}
	if writer.EndedAt == nil && writer.Runtime != pickup.runtime {
		limits = append(limits, "It cannot inspect, message or stop the "+writer.Runtime+" writer session: keep the writer, "+
			"or have its launching Captain or the owner stop that session and its state reported as stopped before a replacement")
	}
	if target.source != nil && *target.source != destinationID {
		source, err := tx.Captain(*target.source)
		if err != nil {
			return nil, err
		}
		origin, err := captainPickup(source)
		if err != nil {
			return nil, err
		}
		if origin.MachineName == nil || pickup.MachineName == nil {
			limits = append(limits, "It may be unable to reach the worktree and unpushed changes: a Captain has not reported its machine")
		} else if *origin.MachineName != *pickup.MachineName {
			limits = append(limits, "It runs on "+*pickup.MachineName+" and cannot reach the worktree and unpushed changes on "+
				*origin.MachineName)
		}
	}
	return limits, nil
}
