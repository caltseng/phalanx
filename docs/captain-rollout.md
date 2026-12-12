# Captain context checkpoints

Default to observe-only checkpoints. Use `shift context --canary` only for an
operator-approved, bounded window on one exact Captain session. When the window ends,
or if the canary regresses, the native action is unsupported, or the evidence is
inconclusive, omit the flag and stop elective compaction. Keep the same session and
full audits, and reconcile effects without undoing them.

Follow [`shift prompt context`](../phalanx/prompts/context.md) for checkpoints.
See `phx shift context --help` for options. In the Copilot app,
`/context` and `/compact` are operator actions; verify the checkpoint prompt's readiness
boundary before compaction.

Record the session, revisions, runtime, routing, workload, audit policy and sample
references for matched baseline and canary windows. Measure native context separately
from payload bytes, and model calls separately from API polls. Expand only on a measured
reduction in native context without delivery, stall detection, latency or safety regressions.
Missing or unmatched evidence is inconclusive. Record the decision and next action.
