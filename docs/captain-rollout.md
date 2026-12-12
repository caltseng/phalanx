# Captain checkpoints and incremental briefings

Default to full reconciliation and observe-only checkpoints. Use `--canary` with
`shift wake` or `shift context` only for an operator-approved, bounded window on one exact
Captain session; omit it to roll back to full reconciliation and observe-only checkpoints.
Keep full audits in both modes. Deploying a new server alone does not activate the canary.

Follow [`shift prompt context`](../phalanx/prompts/context.md) for checkpoints and
[`shift prompt wake`](../phalanx/prompts/wake.md) for briefing reconciliation and acknowledgement.
See `phx shift context --help` and `phx shift wake --help` for options. In the Copilot app,
`/context` and `/compact` are operator actions; verify the checkpoint prompt's readiness
boundary before compaction.

Record the session, revisions, runtime, routing, workload, audit policy and sample
references for matched baseline and canary windows. Measure native context separately
from payload bytes, and model calls separately from API polls. Expand only on a measured
reduction in native context without delivery, stall detection, latency or safety regressions. If evidence
is missing, unmatched or inconclusive, do not claim savings. Record the decision and next
action; on rollback stop elective compaction, retain the same session and reconcile effects
without undoing them.

### Legacy wakes

After fresh deployment/source verification, operators may use
`--legacy-server-revision 3e7c7453c7fd51be42c15b7e01217c3a10894732` for the pre-briefing
server without changing the wake schedule. The client does not verify this assertion.
Legacy wakes return full status without staging or acknowledgement; errors never infer legacy.
