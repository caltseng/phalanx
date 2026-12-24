# Captain child notifications and cleanup

## Routine child notifications

Idle or archived notices and repeated `orphan_session` flags are hints, not authority or
current state. Group notices for the same native session and unchanged state, or for the same
flag identity (kind, subject key, reason, recovery, `notify_owner`, source and `first_seen`),
and reconcile each group once against the latest complete native inventory and Phalanx status;
current evidence beats arrival order. Without fresh status, don't archive. Don't repeat cleanup
or owner escalation for an unchanged flag. Archived and refused records are final; retry a
blocked archive only after its preservation blocker changes. Never suppress a new child
question, error, completion, writer-binding change or new or changed flag. A retired Captain
forwards new actionable events with provenance to its successor or the owner without resuming
coordination. Never archive just to reduce context or token use.

## Creator-owned cleanup

Archive verified finished Phalanx sessions promptly on child completion and ordinary reconciliations,
without waiting for daily worktree maintenance. Archive sessions you created and only other
sessions for which the runtime confirms exact authority. Read your
exact record with `phx shift status --captain <id>` (even after ending; recent lists age out)
and each predecessor's record for its `ended_writers` and `usage_backfill`.

A session normally must be natively ended or stopped, not merely idle, waiting, stale or
trust-blocked. Writers need a `completed`, `failed` or `cancelled` execution, or an ended
abandoned or replaced binding with a confirmed native stop. Captains need `ended`, no
`open_intents`, zero `cleanup_pending` and a registered successor or recorded charter stop;
staleness is not a clean handoff. Never treat a live writer or successor as a helper, and don't
stop a still-running writer just to archive it.

**Copilot App completed writers only:** a freshly verified native idle writer may be archived
without a separate stop when fresh Phalanx status binds that exact native session and writer
to its exact `completed` execution and retired binding. Verify creator ownership (or permitted
ended-predecessor ownership), runtime archive authority and workspace scope. Native and Phalanx
inspection must show no active writer, open PR, queued work, attached automation, pending trust
decision or unanswered input/plan. Immediately run the preservation check below and require
`can_archive: true`: all work must be pushed or durably saved, with no unsaved draft or other
persistent session work left at risk. A stored report does not waive clean/pushed Git checks.
Re-read native and Phalanx state before the archive call; any change or unknown means keep it.
Idle alone is never sufficient. This exception does not cover failed, cancelled, abandoned or
replaced writers, helpers, Captains or other runtimes; their native end/stop rules still apply.
It changes no execution state, writer release, authorization, preservation or refusal guard.

1. Verify the session's state and workspace scope, then immediately run
   `phx shift archive-check --session <ID> --by <your native session ID> --item <item>`.
   For helpers and Captains use `--worktree <actual Git worktree>`, or `--no-worktree` only after
   native inspection proves there is no Git worktree or persistent work. The check fetches the
   origin branch by default. Append `--read-only` when you can read the worktree but cannot
   write to it or its Git metadata. That mode uses current origin refs and existing local
   Git objects, without locking or fetching. Submodules and files that need an external
   clean filter to be verified also block this mode. Missing evidence blocks archival and is recorded
   through the same archive receipts. Both modes require a clean worktree. Repository eligibility
   follows the server registry and this runner's verified checkout mapping, not charter repository lists.
   If a completed writer's PR branch was deleted,
   its recorded delivered head can pass when the exact merge is still on the registered
   origin target. Otherwise the checked branch must contain all local commits. Never reset,
   delete or discard work to pass the check. If `can_archive` is false, keep the session;
   local-work failures keep `orphan_session`.
2. If true and still eligible, call the runtime archive-session tool once. If the native
   operation also removes the direct Git worktree and cannot be scoped to the session alone,
   skip it and record that capability gap. Only on native
   confirmation record
   `phx shift archive-result --session <ID> --by <your native session ID> --outcome archived --reason "<native confirmation>"`.
   If uncertain, inspect the exact native session and backend receipt before any retry.
   If refused or still uncertain, leave the session, record `--outcome refused` with the
   exact reason and notify the owner once; the `orphan_session` flag remains. Never retry a
   refused archive in a loop. Record `archived` later only on native proof that someone archived it.
   Verify the returned session and outcome. On missing or uncertain receipt, reconcile with
   `phx shift archive-status --session <ID> --by <your native session ID>`; repair only the
   missing receipt against native evidence, never repeat a native effect to get a receipt.

### Retirement sweep

On retirement and each cleanup-only wake, read `phx shift status --captain <retiring ID>`
and verify `captain` matches you and is ended. Refresh the complete native inventory (all
pages). Without waiting for notices, apply *Creator-owned cleanup* above to every eligible
Phalanx child you created. Never archive yourself, the current Captain, successors or unrelated
sessions. Preserve open PRs, unfinished work, pending input, plans and trust decisions.
Archive native sessions only; never remove Git worktrees or substitute local backups.

Select work with `phx shift retirement-batch --captain <retiring ID> --by <your native session ID>
--inventory <file>`. From the fresh inventory, project a JSON list of natively verified writer
records with `session_id`, `creator` (the exact native creator ID), `writer_id`, `execution_id`
and `item_id`. Include only archival candidates or exact owned children with a known blocker
before preservation; use `blocked_reason` for the specific sanitized reason in the latter
case. For an existing blocked receipt, supply `changed_blocker_at` (its exact `updated_at` from
`archive-status`) only with fresh evidence that its blocker changed. Keep unknowns and report
inventory gaps in handoff evidence; reconcile already-confirmed native archives with missing
receipts under *Creator-owned cleanup*, not by archiving again.

The command is read-only. It prefers the rolling `ended_writers` window, checks exact session
bindings even behind a full blocked window, and returns at most 100 `actions`, plus `held`
reasons. Recheck each action against native state before acting. For an action with a
`blocked_reason`, record `archive-result --outcome blocked` with that reason; otherwise follow
the preservation check, fresh eligibility check and native-confirmation steps above.
Never rotate blockers by rewriting them. Refresh both sources after progress and drain newly
exposed entries.

Stop when a fresh pass finds no actionable progress. Carry unresolved IDs, reasons and resume
triggers in handoff evidence. Only if a batch ends with actionable owned cleanup left, retain
a bounded cleanup-only wake; cancel it when drained or blocked. `cleanup_pending` includes
live writers and blockers, not a reason to spin. Never resume dispatch or coordination.

### Predecessor cleanup

On the successor's first wake, after capacity fill, run `phx shift cleanup-handoff --captain <your ID>`.
This reads the persisted lineage, exact creator sessions and pending writer/receipt records.
Follow `next_lineage_anchor` on later bounded passes until caught up; do not re-send unchanged blockers.
The rolling writer window is not proof of complete native inventory. When pending work exceeds
the window, page through fresh native inventory for that exact creator, verify each candidate
against its exact Phalanx execution and writer binding, and look up its exact archive receipt.
If the runtime cannot expose those sessions, record the missing inventory capability; do not
treat the lineage page as drained. After handoff and when new
completion, authority or receipt evidence arrives, refresh the exact predecessor and archive status.

The successor owns follow-through, not archive authority. Use the creator's cleanup-only wake or
send a targeted request to the exact creator using supported native messaging, if available and
actionable. An owner-authorized native controller can act only when the runtime explicitly grants
that operation for the exact session. Otherwise record the blocked session and exact missing
creator/coordinator transfer or delegated archive capability with the existing archive receipt
and report it once. Do not call archive merely to test authority. Never detach, reparent, stop,
delete files or impersonate the creator to clear a blocker. An unchanged blocker stays pending.

### Non-blocking usage backfill

For each `usage_backfill` entry, verify the exact native writer and its final turn. Use
`session_id`, `usage_series.window_start` (or `created_at` when there is no series), and
`ended_at` as the cutoff, not the current time. Collect when convenient, before or after
archiving; pending usage never blocks `archive-check`.

Collect with
`phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native`.
If no native source applies, use a verified `--file` snapshot or leave usage pending.
For Copilot App, run the query from
`phx shift prompt copilot-usage-query` using those values.

Submit the row:

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native ROW.json
```

If the query has no row, the history is inaccessible, or the existing series cannot be
collected from this source, record the specific sanitized reason instead:

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --unavailable "REASON"
```

Use the acting Captain's ID and the entry's item, execution, and writer IDs. Never broaden
the window or start a different series.
