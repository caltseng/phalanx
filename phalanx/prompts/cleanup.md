# Captain child notifications and cleanup

## Routine child notifications

Treat idle/archived notices and repeated `orphan_session` flags as hints, not authority or current
state. Coalesce only notices for the same native session and unchanged reported state, or an exact
flag identity (kind/subject key/reason/recovery/`notify_owner`/source/`first_seen`); reconcile once per
group against the latest complete native inventory and Phalanx status. Arrival order never overrides
current evidence. If fresh status is unavailable, preserve uncertainty and do not archive. Do not
repeat cleanup or owner escalation for an unchanged flag. Archived and refused records are terminal;
retry a blocked archive only after its concrete
preservation blocker changes. Never suppress a new child question, error, completion, writer-binding
change or changed/new flag. A retired Captain forwards new actionable events with provenance to its
registered successor/owner without resuming dispatch or coordination. Never archive solely to reduce
context or token use.

## Creator-owned cleanup

Only the runtime creator may archive a session. Read your exact Captain record using
`phx shift status --captain <id>` even after ending; recent lists age out. Eligible sessions must be
natively ended/stopped, not merely idle/waiting/stale/trust-blocked: writers need `completed`,
`failed` or `cancelled` executions, or ended abandoned/replaced bindings with confirmed native stop;
Captains need `ended`, no `open_intents`, zero `cleanup_pending` and a registered successor or
recorded charter stop. Stale alone is not a clean handoff. Preserve work before including all your
ended/stopped helpers. Do not stop a still-running terminal writer merely to archive it.

1. Verify native creator, session state and workspace removal scope. Immediately run
   `phx shift archive-check --session <ID> --by <your native session ID> --item <item>`.
   For helpers/Captains substitute `--worktree <actual Git worktree>`, or `--no-worktree` only
   after native inspection proves no Git worktree/persistent work. The check fetches the origin
   branch and requires clean/pushed work. Never reset/delete/discard work to pass.
   If `can_archive` is false, preserve the session/work; local-work failures retain `orphan_session`.
2. If true, call the runtime archive-session tool once, then record
   `phx shift archive-result --session <ID> --by <your native session ID> --outcome archived --reason "<native confirmation>"`.
   Refused/uncertain calls leave the session alone: record `--outcome refused` and exact reason,
   notify the owner once; durable `orphan_session` remains. Never retry a refused archive in a loop;
   later checks suppress it. Record archived later only after native proof of owner/creator archival.
