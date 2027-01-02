package application

import (
	"fmt"
	"time"

	"github.com/caltseng/phalanx/server/internal/storage"
)

var stageActions = map[Stage]string{
	Development: "implements the requested change", SelfReview: "reviews its own change",
	Publication: "opens the pull request", Delivery: "gets the pull request merged",
	ReportDrafting: "drafts the report", ReportReview: "reviews the report", ReportStorage: "submits the report",
}

// operatorNextStep says, without internal vocabulary, who acts next on an open execution and what resumes it.
func operatorNextStepFor(row storage.OperatorRow, state State, decision *PickupDecision, dependencies []operatorDependency,
	current operatorContext, writer *operatorWriter, waitSince *string) operatorNextStep {
	live := writer != nil && row.WriterEndedAt == nil
	captainID := row.WriterCaptainID
	if decision != nil && len(decision.CaptainIDs) == 1 {
		captainID = &decision.CaptainIDs[0]
	}
	captain := operatorActor{Kind: "captain", Name: "Captain", CaptainID: captainID}
	owner := operatorActor{Kind: "owner", Name: "Owner"}
	server := operatorActor{Kind: "server", Name: "Phalanx server"}
	worker := captain
	if live {
		worker = operatorActor{Kind: "writer", Name: writer.Name, Session: &writer.SessionLink, CaptainID: writer.CaptainID}
	}
	since := waitSince
	if since == nil {
		since = &row.LastAdvancedAt
	}
	step := func(summary, action string, actor operatorActor) operatorNextStep {
		return operatorNextStep{summary, action, actor, since}
	}
	// writerStep names the bound writer, or asks a Captain to start one when none is running.
	writerStep := func(summary, action string) operatorNextStep {
		if live {
			return step(summary, "The writer "+action, worker)
		}
		return step(summary, "A Captain starts a writer that "+action, captain)
	}
	switch {
	case state.Stopping != nil && live:
		return step("Stopping: the bound writer has not confirmed that it stopped",
			"The writer confirms it stopped and reports any unfinished actions", worker)
	case state.Stopping != nil && state.PendingOutput != nil:
		return step("Stopping: Phalanx is saving the final record", "Phalanx finishes saving it", server)
	case state.Stopping != nil:
		return step("Stopping: no writer is running, but the stop is not recorded yet", "A Captain records the stop", captain)
	case row.FinalizationStalled:
		return step("Saving the final report keeps failing", "The owner checks storage and retries saving the report", owner)
	case state.PendingOutput != nil:
		return step("Phalanx is saving the final report", "Phalanx retries saving it automatically", server)
	case state.Status == WaitingForInput && state.Wait != nil && waitsOnCaptain(state.Wait.Trigger):
		return step(state.Wait.Reason, "A Captain gives direction, or escalates it to the owner", captain)
	case state.Status == WaitingForInput:
		return step("The writer asked the owner a question", "The owner answers the open question", owner)
	case row.BlockedCount > 0:
		summary := fmt.Sprintf("Waiting for %d prerequisites", row.BlockedCount)
		actor := operatorActor{Kind: "prerequisite", Name: "Prerequisite work"}
		if len(dependencies) > 0 {
			summary = dependencyWaitText(dependencies)
			root := dependencies[0].Chain[len(dependencies[0].Chain)-1]
			url := "/operator/items/" + root.ItemID
			actor = operatorActor{Kind: "prerequisite", Name: root.Title, URL: &url}
		}
		then := "a Captain starts this item"
		if live {
			then = "the writer continues"
		}
		return step(summary, "Once the prerequisites reach their milestones, "+then, actor)
	case row.Status == "waiting_for_external" && state.ExternalHold != nil:
		summary := "Waiting on an outside prerequisite"
		if state.Wait != nil {
			summary += ": " + state.Wait.Reason
		}
		return writerStep(summary, "confirms it is resolved and resumes work")
	case current.Pickup.Holds[row.ID] != "" && (decision == nil || decision.Code == "held"):
		return step("A Captain is holding this item: "+current.Pickup.Holds[row.ID],
			"The Captain releases the hold or starts it", captain)
	case row.Status == "queued" && !live && decision != nil:
		return queuedStep(row, *decision, current, step, captain, owner)
	case live && present(row.BuildingRequestedAt) && !boolValue(row.WriterBuilding):
		since = row.BuildingRequestedAt
		reason := current.Pickup.buildingWait(*row.BuildingRequestedAt, textValue(row.WriterID))
		return writerStep(reason, "retries acquiring a Building slot before making changes")
	case row.Status == "queued":
		return writerStep("The writer finished a step and has not started the next one",
			"starts the next step: "+stageActions[state.Stage])
	case row.Stage == "delivery" && row.Status == "waiting_for_external":
		return deliveryStep(row, state, step, writerStep)
	case row.Status == "waiting_for_external":
		summary := "Waiting on an outside condition"
		if state.Wait != nil {
			summary += ": " + state.Wait.Reason
		}
		return writerStep(summary, "confirms it is resolved and continues")
	case live && row.WriterConfirmedAt == nil:
		since = row.WriterCreatedAt
		return step("The writer session has not confirmed that it started",
			"A Captain confirms the writer session or starts it again", captain)
	case live:
		return step("The writer is working", "The writer "+stageActions[state.Stage], worker)
	}
	return step("No writer is running this item", "A Captain starts a writer", captain)
}

func queuedStep(row storage.OperatorRow, decision PickupDecision, current operatorContext,
	step func(string, string, operatorActor) operatorNextStep, captain, owner operatorActor) operatorNextStep {
	capacity := current.Pickup.Capacity
	switch decision.Code {
	case "eligible":
		summary := "Ready to start; a writer slot is free and no Captain has started it yet"
		if dispatch, ok := current.Dispatch[row.ID]; ok {
			summary = fmt.Sprintf("Ready to start: number %d of %d in pickup order; a writer slot is free and no Captain has started it yet",
				dispatch.Position, dispatch.Of)
		}
		return step(summary, "A Captain starts this item's writer", captain)
	case "capacity":
		summary := "Building slots are kept for pull request fixes"
		if capacity.ActiveWriters >= capacity.MaxWriters {
			summary = fmt.Sprintf("All %d writer slots are in use", capacity.MaxWriters)
		} else if capacity.BuildingWriters >= capacity.MaxBuildingWriters {
			summary = fmt.Sprintf("All %d building slots are in use", capacity.MaxBuildingWriters)
		}
		return step(summary, "A slot frees up and a Captain starts this item", captain)
	case "paused":
		return step("Dispatch is paused", "The pause ends or the owner resumes dispatch", owner)
	case "retry":
		return step("A retry is scheduled for "+automaticISO(time.UnixMilli(*row.RetryAt).UTC()),
			"At that time a Captain can start it again", captain)
	case "not_ready":
		summary := "Not scheduled to start yet"
		if row.ReadySince != nil {
			summary = "Scheduled to start at " + automaticISO(time.UnixMilli(*row.ReadySince).UTC())
		}
		return step(summary, "A Captain can start it once that time passes", captain)
	case "uninitialized":
		return step("Online Captains have not reported which repositories they can work in",
			"A Captain reports its repository readiness", captain)
	case "no_captain":
		return step("No Captain is online to start it", "The owner starts a Captain, or an existing Captain checks in", owner)
	case "repository_blocked":
		return step("No online Captain has a usable checkout of this repository",
			"A Captain sets up the repository and reports it ready", captain)
	}
	return step("Waiting for a Captain", "A Captain checks this item", captain)
}

func deliveryStep(row storage.OperatorRow, state State, step func(string, string, operatorActor) operatorNextStep,
	writerStep func(string, string) operatorNextStep) operatorNextStep {
	current := nullableTextEqual(row.PRCIHeadSHA, row.PRHeadSHA)
	github := operatorActor{Kind: "github", Name: "GitHub pull request", URL: state.PrimaryPR}
	if row.PRURL != nil {
		github.URL = row.PRURL
	}
	switch {
	case boolValue(row.WriterBuilding):
		return writerStep("The writer is updating the pull request", "reviews and publishes the update")
	case present(row.HandoffHead) && !nullableTextEqual(row.PRHeadSHA, row.HandoffHead):
		return writerStep("The reviewed update is not on the pull request yet", "publishes the reviewed update")
	case row.PRConflict:
		return writerStep("The pull request has merge conflicts", "brings in the target branch and publishes the fix")
	case current && textValue(row.PRCI) == "failed":
		return writerStep("Required checks failed on the pull request", "fixes the failures and publishes the update")
	case state.PublicationMode == DraftMode:
		return step("Waiting for GitHub to confirm the draft pull request",
			"GitHub shows the draft has the reviewed changes and the right target branch", github)
	case !current || textValue(row.PRCI) == "pending":
		return step("Waiting for required checks on the pull request", "GitHub reports the checks passing", github)
	}
	return step("Waiting for review and merge on GitHub", "The pull request is approved and merges", github)
}
