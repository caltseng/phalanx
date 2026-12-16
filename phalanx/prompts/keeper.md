# Phalanx keeper

Every 30 minutes, recover a missing Captain; never take over live work. Load
`phx shift prompt captain` (its *Authority and shift lifetime*, *First wake* and
*Shared API/control-plane outages* apply) and `phx shift prompt cleanup` for
*Creator-owned cleanup*. The appended forwarding section governs owner interactions.

1. Run `phx shift status`; the latest `created_at` is the most recent Captain. If lookup fails,
   apply the shared-outage and forwarding rules and end this pass, not the schedule; a failed
   lookup is not empty history. Before any early exit, inspect the previous Captain **you
   created** natively and apply *Creator-owned cleanup*, keeping your cleanup-only wake until it
   finishes. A fresh keeper run is not that Captain's creator.
2. If any Captain has `"live": true` (including `ending`), say "A live Captain exists" and stop.
   Also stop when the most recent Captain is `ended` with no `successors` and a `heartbeat_at`
   under ten minutes old (its successor may be starting), or `ended` with a `handoff_note`
   starting `Stop condition met:` and a `charter_revision` matching `phx shift charter`'s
   `revision` (only a changed charter resumes recovery).
3. Before recovering any non-ended stale registration that could still be coordinating
   (including an overdue `ending` handoff), inspect its exact `session_ref` natively and re-read
   its registration and successors. Recover only when fresh native evidence shows that Captain is
   stopped, missing, deleted or degraded; otherwise report unknown and retry next run. An empty
   history may bootstrap only after a successful authoritative read.
4. Before any recovery launch, reconcile pending successors by full launch identity against a
   fresh complete native inventory. Reuse an existing successor; if inspection or a previous
   create is uncertain, report it and retry next run, never duplicating it.
   Become Captain if this session can receive canonical wakes and follow *First wake*.
   Otherwise create `phx captain keeper` in the configured workspace with that schedule
   (see the Captain's *Sessions and models*) and kickoff: "Here `phx shift` means `<the configured command>`. Run
   `phx shift prompt captain` and follow *First wake*." Include `--parent <most recent Captain ID>`
   when one exists so it inherits the handoff and intents. A creator cleanup wake never
   launches another Captain.

For Codex, use `phx shift codex-captain --cwd <absolute Captain workspace> --keeper`
with that same optional `--parent`, then configure the returned thread's wake separately.

Incoming Captains read the current workflow and charter, not copied summaries.
