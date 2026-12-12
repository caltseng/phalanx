# Captain wake

After compaction, load `phx shift prompt context`, then `phx shift prompt captain`.
Use the recorded heartbeat, charter and reinforcement; resume *Every wake* at step 2
(*Fill capacity first*). Follow the Captain's scout, progress, handoff, hygiene and outage rules.

Reconcile full status and repositories by default. Only a bounded, operator-approved `--canary` uses deltas
and skips Captain work when `wake_gate.model_action_required` is false; keep audits full
and omit `--canary` to roll back. See [metrics](../../docs/usage.md#captain-incremental-briefings).

After reconciliation, run the returned `briefing.acknowledgement_arguments` for
`phx shift briefing-ack` exactly when present. Never acknowledge unread or failed output.
Reconcile `briefing.legacy_status` fully without acknowledgement.
