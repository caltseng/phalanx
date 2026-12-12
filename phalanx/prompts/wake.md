# Captain wake

After compaction, load `phx shift prompt context`, then `phx shift prompt captain`.
Use the already recorded *Every wake*, step 1's heartbeat and returned charter/reinforcement instructions.
Read the `issue_scout` result and continue the canonical Captain workflow at step 2 (*Fill capacity first*).
Follow *Own progress and unblock delivery*, *Ending a shift*, *Resource hygiene and stale previews* (step 7)
and *Shared API/control-plane outages*.

Follow the [operator rollout rule](../../docs/captain-rollout.md). Reconcile status and repositories
as directed by the briefing; skip Captain work only when `wake_gate.model_action_required` is false.

After reconciliation, run the returned `briefing.acknowledgement_arguments` for
`phx shift briefing-ack` exactly when present. Never acknowledge unread or failed output.
Reconcile `briefing.legacy_status` fully without acknowledgement.
