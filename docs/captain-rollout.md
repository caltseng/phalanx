# Captain checkpoints and incremental briefings

Default to full reconciliation and observe-only checkpoints. Use `--canary` with
`shift wake` or `shift context` only for an operator-approved, bounded window on one exact
Captain session. When the window ends, or if the canary regresses, the native action is
unsupported, or the evidence is inconclusive, omit the flag from both commands and stop
elective compaction. Keep the same session and full audits, and reconcile effects without
undoing them. Deploying a new server alone does not activate the canary.

Follow [`shift prompt context`](../phalanx/prompts/context.md) for checkpoints and
[`shift prompt wake`](../phalanx/prompts/wake.md) for briefing reconciliation and acknowledgement.
See `phx shift context --help` and `phx shift wake --help` for options. In the Copilot app,
`/context` and `/compact` are operator actions; verify the checkpoint prompt's readiness
boundary before compaction.

A routine wake shares one bounded open-work listing and one flag read across scheduling
and briefing. The briefing refreshes both reads when the heartbeat changes scope or
liveness, crosses the previous expiry deadline, or may park queued work outside the charter.
It also refreshes when a non-active Captain wakes or a scout page may have admitted work.
The briefing uses the scout's latest successful view; a scouting error still
triggers recovery reads. A listing that exceeds its page limit fails rather than staging a
briefing from partial work.

Record the session, revisions, runtime, routing, workload, audit policy and sample
references for matched baseline and canary windows. Measure native context separately
from payload bytes, and model calls separately from API polls. Expand only on a measured
reduction in native context without delivery, stall detection, latency or safety regressions.
Missing or unmatched evidence is inconclusive. Record the decision and next action.

### Briefing digest rollout

The server computes the snapshot digest and decides whether to replay a pending briefing.
Upgrade the server first and verify that a briefing can be prepared without a client digest
and acknowledged with the returned digest before upgrading the CLI. The upgraded server
still validates any digest an older CLI supplies. Older servers require a client digest,
so don't downgrade the server until the new CLI has been rolled back.
Briefing and status size fields measure compact JSON, not native context usage.

### Legacy wakes

After fresh deployment/source verification, operators may use
`--legacy-server-revision 3e7c7453c7fd51be42c15b7e01217c3a10894732` for the pre-briefing
server without changing the wake schedule. The client does not verify this assertion.
Legacy wakes return full status without staging or acknowledgement; errors never infer legacy.
