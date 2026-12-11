# Captain context checkpoints

Keep normal work around 50k-80k working-context tokens; consider a checkpoint at 60k,
not a cap or a wake trigger. Use a fresh native reading of this session's context, not
cumulative usage or prompt-input size. Observe only by default. Follow the operator's
[bounded canary procedure](../../docs/usage.md#captain-context-checkpoints) before changing
behavior. Above 80k, record the reason and next safe opportunity for an exception (e.g.
in-flight work, urgent delivery, shared outage, or unsupported telemetry/tool). Keep working.

After a bounded batch, without delaying runnable work or liveness, check
`phx shift context --captain <id> --session-ref <exact native ref>` with verified telemetry
and method, and `--canary` only for the approved session/window. `prepare_checkpoint` is
advice, not a receipt. Before elective compaction:

1. Finish or fence in-flight effects; defer while a mutation is still in flight, authority
   cannot be verified, or a checkpoint cannot be retained. Read fresh `shift status --captain`
   and charter. Keep the same registration, native session, schedule and writers.
2. Save one small note named `phalanx-captain-context-checkpoint` in this session's private,
   durable runtime artifacts. Record the Captain/session binding, charter revision and
   timestamp; affected item/execution/writer/native binding IDs and expected stage/version;
   unresolved operation identities, observed evidence and unknown outcomes; blockers with
   actors/resume triggers, verified decision references and pending actions. Record receipts
   in their existing controls, not just in the note. Save references instead of copying
   status dumps, raw messages, sensitive data or credentials. The note is not authority or
   a replay queue. If no private durable artifact is supported, mark unavailable and continue.
3. Use only a supported compaction action in that exact session, or give the operator the
   supported UI procedure. No clear, fork, restart, replacement or re-registration. If the
   action is unavailable or its outcome is unknown, report the reason, responsible runtime
   operator and next supported action; don't retry blindly. Omit `--compaction-count` if
   cumulative successful runtime telemetry is unavailable; omission preserves known counts.

On resumption, read the checkpoint before acting, re-read the current charter, exact
`shift status` and relevant native/GitHub evidence. Reconcile uncertain effects first using
*Launch identity/recovery* and the existing versioned/receipt controls. A pending note,
missing reply, stale session or changed charter is not proof an operation failed or that
old authority still applies. Resolve or retain each pending action with its resume
trigger, then retire the reconciled note. Resume normal wakes, audits and delivery gates.
If recovery hits an outage, apply *Shared API/control-plane outages* without interpreting
missing data as absence.
