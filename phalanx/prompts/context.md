# Captain context checkpoints

Compaction keeps a long-running Captain responsive; it never ends the shift. Never clear,
fork, restart, replace or re-register a session to shrink context. Compact only when the
runtime offers it, at a quiet point between batches: no mutation in flight, current authority
verified and no queued wake or work waiting.

Before compacting, read fresh `shift status --captain` and the charter, then save one small
private note named `phalanx-captain-context-checkpoint` in this session's durable runtime
artifacts. Record the Captain and session binding, charter revision and time; affected item,
execution, writer and native binding IDs with their expected stage and version; unresolved
operations and unknown outcomes; and references to open blocker records under
[Keep work moving](captain.md#keep-work-moving).
Store references, not status dumps, raw messages, sensitive data or credentials. Receipts
belong in their existing controls; the note is neither authority nor a replay queue. If the
runtime has no private durable artifacts, note that and continue. Report
`--compaction-count` only from cumulative runtime telemetry.

On resumption, read the checkpoint first, then re-read the current charter, exact
`shift status` and relevant native and GitHub evidence. Reconcile uncertain effects through
*Launch identity/recovery* and the existing versioned receipt controls; a pending note,
missing reply or stale session doesn't prove an operation failed or that old authority still
applies. Follow [Keep work moving](captain.md#keep-work-moving) for open blockers, then
retire the note and resume normal wakes. If recovery hits an outage, apply *Shared API/control-plane outages*.
