package application

import (
	"context"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
	"github.com/caltseng/phalanx/server/internal/storage"
)

type ArchiveStatusView struct {
	Record        *storage.Archive        `json:"record"`
	Writers       []storage.ArchiveWriter `json:"writers"`
	Active        bool                    `json:"active"`
	UsageBackfill []UsageBackfillView     `json:"usage_backfill"`
}

func archiveStatus(tx storage.Tx, sessionID string) (ArchiveStatusView, error) {
	var result ArchiveStatusView
	record, err := tx.Archive(sessionID)
	if err != nil {
		return result, err
	}
	writers, err := tx.ArchiveWriters(sessionID)
	if err != nil {
		return result, err
	}
	active := false
	for _, writer := range writers {
		active = active || writer.ItemActive
	}
	captains, err := tx.AllCaptains()
	if err != nil {
		return result, err
	}
	// Reported runtime aliases widen the protected identities; they never permit archival.
	identities := map[string]bool{sessionID: true}
	for _, captain := range captains {
		sessions, err := storedSessions(captain.SessionsJSON)
		if err != nil {
			return result, err
		}
		for _, session := range sessions {
			names := append([]string{session.ID}, session.Aliases...)
			for _, name := range names {
				if sessionIdentity(name) == sessionID {
					for _, other := range names {
						identities[sessionIdentity(other)] = true
					}
					break
				}
			}
		}
	}
	ids := []string{}
	matching := []storage.Captain{}
	for _, captain := range captains {
		if !identities[sessionIdentity(captain.SessionRef)] {
			continue
		}
		ids = append(ids, captain.ID)
		matching = append(matching, captain)
	}
	details, err := tx.CaptainDetailsBatch(ids)
	if err != nil {
		return result, err
	}
	for _, captain := range matching {
		detail := details[captain.ID]
		clean := captain.HandoffNote != nil && strings.HasPrefix(*captain.HandoffNote, "Stop condition met:")
		if !clean {
			clean = detail.HasHistoricalSuccessor
		}
		active = active || captain.State != "ended" || len(detail.OpenIntents) > 0 || detail.CleanupPending > 0 || !clean
	}
	return ArchiveStatusView{Record: record, Writers: writers, Active: active}, nil
}

func (a *App) ArchiveStatus(ctx context.Context, sessionID string) (any, error) {
	var result any
	err := a.Store.Read(ctx, func(tx storage.Tx) error {
		status, err := archiveStatus(tx, sessionID)
		if err != nil {
			return err
		}
		rows, err := tx.ArchiveUsageBackfill(sessionID, usageBackfillFilter())
		if err != nil {
			return err
		}
		status.UsageBackfill = usageBackfillViews(rows)
		result = status
		return nil
	})
	return result, err
}

func (a *App) RecordArchive(ctx context.Context, request contract.SessionArchive) (any, error) {
	var result any
	err := a.Store.Write(ctx, func(tx storage.Tx) error {
		status, err := archiveStatus(tx, request.SessionID)
		if err != nil {
			return err
		}
		if status.Active && request.Outcome == "archived" {
			return &Conflict{"The session still owns a writer or an unfinished Captain handoff"}
		}
		previous := status.Record
		if previous != nil && (previous.Outcome == "archived" || previous.Outcome == "refused" && request.Outcome != "archived") {
			result = previous
			return nil
		}
		if err := tx.RecordArchive(request.SessionID, request.Outcome, request.Reason, request.ReportedBy, timestamp(a.Clock())); err != nil {
			return err
		}
		updated, err := tx.Archive(request.SessionID)
		if err != nil {
			return err
		}
		result = updated
		return nil
	})
	return result, err
}
