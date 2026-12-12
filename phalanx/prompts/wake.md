# Captain wake

After compaction, load `phx shift prompt context`, then `phx shift prompt captain`.
Use the already recorded *Every wake*, step 1's heartbeat and returned charter/reinforcement instructions.
Read the `issue_scout` result and continue the canonical Captain workflow at step 2 (*Fill capacity first*).
Follow *Own progress and unblock delivery*, *Ending a shift*, *Resource hygiene and stale previews* (step 7)
and *Shared API/control-plane outages*.

Reconcile full status and repositories by default. A bounded, operator-approved `--canary` uses deltas
and skips Captain work when `wake_gate.model_action_required` is false; keep audits full
and omit `--canary` to roll back. See [metrics](../../docs/usage.md#captain-incremental-briefings).

After reconciliation, run the returned `briefing.acknowledgement_arguments` for
`phx shift briefing-ack` exactly when present. Never acknowledge unread or failed output.
Reconcile `briefing.legacy_status` fully without acknowledgement.
