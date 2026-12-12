# Observed writer usage

Scribe execution details show **Observed usage**, defaulting to writer usage for the current
execution, with a separately labeled all-executions item subtotal. This is optional telemetry,
not an invoice, billing monitor or admission control. Missing values are unavailable, never
zero. Captain/shared reviewer overhead is unallocated, not apportioned to items. Self-review
in the writer's session is already included. Account quota is separate; see
[provider quota monitoring](#provider-quota-monitoring).

## Native collection and authorization

The existing authorized runtime agent transports a numeric snapshot; the Python client does
not attach to desktop internals. Use `phx work usage --file SNAPSHOT.json` with the current
writer credential, including during attempt-free delivery. An owner/runner-authenticated live
Captain in the item's repository scope can use:

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --file SNAPSHOT.json
```

The API routes are `POST /v1/writer/usage` (snapshot body) and
`POST /v1/items/{item}/executions/{execution}/writers/{writer}/usage`
(`{"captain_id":"CAPTAIN","snapshot":{...}}`). Runtime and native session must exactly match the
confirmed writer, not its display name, app workspace alias or attempt ID. The trusted runner
token and Captain repository scope are the existing authorization boundary; the current server
has no separate multi-account/workspace grant model. Native tools must also authorize access
to that exact session in the caller's account/backend. `account` is an opaque source-account
partition label, not a credential and not proof of provider access.

The clients transport the snapshot JSON object unchanged; the Go API validates its
allowlisted fields, measurements, and observation window.

In the Copilot App, resolve the actual native identity with the supported session metadata
tool, then compare it with `work status`'s confirmed `writer.session_id`. For a recent,
newly created item-exclusive session, use the App's **read-only `session_store_sql` tool** with
`source: "local"` and substitute only the confirmed authorized identity:

```sql
SELECT COUNT(*) AS events,
       SUM(e.input_tokens) AS input_tokens, SUM(e.output_tokens) AS output_tokens,
       SUM(e.cache_read_tokens) AS cache_read_tokens,
       SUM(e.cache_write_tokens) AS cache_write_tokens
FROM assistant_usage_events e
WHERE e.session_id IN (
  SELECT s.id FROM sessions s
  WHERE s.id = '<confirmed-native-session-id>'
    AND substr(s.created_at, 1, 10) >= date('now', '-7 days')
)
```

This selects the **whole lifetime of a recently created session**, not seven days of usage.
No rows/null aggregates mean unavailable. Map only the four numeric sums to `tokens`; no raw
messages, arbitrary result fields, `cost`, prompts or credential files are transported.
The query tool is supplied by the App, not callable by name from Python. The runtime agent
writes the allowlisted JSON below outside the checkout and submits it at an ordinary progress
or Captain observation. Use an increasing observation sequence, not event count as billing
identity. Cumulative snapshots replace rather than add event sums. Local/cloud mirrors, SDK
metrics and per-model partitions must not be added to this authoritative aggregate.

Codex App has no verified read-only export for its bound Desktop thread, so automatic Codex
capture is unavailable. Do not start an app-server to resume a thread, read private rollout
files or use an unrelated CLI session; a manual App UI observation may use this contract
with an `estimated` basis.
## Snapshot contract

Example shape only; replace placeholders and timestamps with verified source metadata:

```json
{
  "runtime": "copilot-app",
  "provider": "github-copilot",
  "account": "opaque-authorized-account",
  "origin": "app-local-history",
  "session_id": "confirmed-native-session",
  "source": "app_session_metadata",
  "source_version": "actual-app-build",
  "epoch": "session-created",
  "model": null,
  "sequence": 1,
  "window_start": "<RFC 3339 start>",
  "cutoff": "<RFC 3339 cutoff>",
  "observed_at": "<RFC 3339 cutoff>",
  "scope": "item_exclusive",
  "status": "pending_final",
  "reason": "Last native turn and source lag not yet observed",
  "tokens": {"input": 12, "output": 0, "cache_read": null, "cache_write": null},
  "credits": null,
  "money": null
}
```

The API rejects unknown keys, rewinds and non-monotonic sequences, and conflicts instead
of summing incompatible series; see the [OpenAPI contract](../server/internal/httpapi/contract-docs/openapi.json).
Submit cumulative snapshots: each replaces the previous one. Statuses are `observed`,
`partial`, `unavailable` and `pending_final`. For a reset, fork or missing baseline, submit
`unavailable` with a sanitized reason. Only newly created item-exclusive sessions enter
subtotals; shared or resumed histories use `session_lifetime` and stay excluded.

`credits` and `money` are per-source rows, never summed across providers. Copilot history
`cost` is a billing-multiplier aggregate, **not verified credits or USD**.

A writer credential still ends at delivery. Later in-scope Captain observations may update
only telemetry, with a cutoff within the ended ownership; otherwise leave coverage partial
or pending-final. Usage never reopens work, retains capacity or delays delivery.

## Captain context checkpoints

Follow [`shift prompt context`](../phalanx/prompts/context.md). `shift context` reads the
exact registration and validated charter; it does not heartbeat, write a checkpoint,
query the runtime, compact, or change a delivery decision. Example with a verified native
reading of 64,000 tokens and a supported operator action:

```text
phx shift context --captain CAPTAIN --session-ref NATIVE_SESSION --used-tokens 64000 --runtime-method operator
```

Omit unknown inputs. `--runtime-method native` is only for a verified agent-callable action
on the bound session. In the [GitHub Copilot app][app-slash], an operator can open the exact
Captain chat, use `/context` to read its working context, and use `/compact` only after
verifying the [single-use readiness boundary](../phalanx/prompts/context.md). A checkpoint
alone is not permission to compact. No agent-callable action or guarantee of an idle boundary
for the bound App session has been verified. Never send `/compact` as ordinary chat text or
attach another CLI/SDK.
Afterward, use a fresh reading and actual native success evidence, and ask the same Captain
to resume from its checkpoint. If the runtime cannot supply the inputs or a private checkpoint,
record the gap and next action with the runtime operator. Normal Captain work continues.

**Adoption.** The Captain/runtime operator privately records installed client and prompt
revisions, session, source/runtime build, sample IDs (or manifest digest and count), windows
and coverage. Record observe-only, canary, adopted, rolled back or blocked in existing adoption
evidence, with the reason, responsible actor and resume trigger. A main push deploys Cloud Run
after CI, but that deployment does not activate incremental delivery: default wakes remain full
reconciliations. Activate deltas only by passing `--canary` to `shift wake` for the one
operator-approved bounded session/window; remove the flag to roll back to full reconciliations.
Keep existing checks and full audits in both modes.

1. **Observe only:** collect a baseline with existing behavior and full audits. Incremental
delivery remains disabled in this phase. Sample native
   context at the same wake boundary and before/after any native compaction. Separately record
   model calls and per-call input distribution, cached reads/writes, new input and output from
   supported exact-session telemetry. Don't add cache writes to input or count API polls as
   model calls. Compute new input only if the provider documents compatible totals. Record
   billed units only if verified; missing values are unknown. Record actionable vs unchanged
   wakes, trigger-to-action and runnable-to-progress/delivery latency, stall detection and
   escalation timing, and safety exceptions (duplicates, lost receipts, skipped checks or
   changed bindings).
2. **Canary:** approve one exact Captain session and one bounded window, with the same workload
   strata (runnable, waiting/unchanged, stall/recovery), runtime, model/routing and audit policy.
   Add `--canary` only for that window; it is the supported activation switch. On
   `prepare_checkpoint`, follow the checkpoint policy and supported native procedure once, then
   verify the binding and pending actions. Compare
   p50/p95 context and latency, counts, usage and outcomes for both windows. Label drift or
   unmatched cohorts. Input per call alone does not verify context size.
3. **Decide or roll back:** expand only after a matched reduction in context, with recorded
   progress, delivery and stall detection/escalation, no audit or safety regressions, and no
   latency regression beyond predeclared tolerances. Unobserved recovery remains unverified.
   For a regression, unsupported action or inconclusive window, remove `--canary` to restore
   full-reconciliation behavior and stop elective compaction. Retain the session and full audits;
   reconcile effects and return to
   prior native behavior without undoing accepted effects or reconstructing the old transcript.
   Keep the rollout bounded until any gap has an owner, next step and evidence of resolution.

[app-slash]: https://docs.github.com/copilot/reference/github-copilot-app-reference/slash-commands

## Captain incremental briefings

The `shift wake` result reports the mode, whether a full reconciliation is required, pending
revision/digest, `briefing_bytes`, `status_snapshot_bytes`, `change_count` and `unchanged`.
The server computes the snapshot digest and decides whether to replay a pending briefing.
Upgrade the server first and verify that a briefing can be prepared without a client digest
and acknowledged with the returned digest before upgrading the CLI. The upgraded server
still validates any digest an older CLI supplies. Older servers require a client digest,
so don't downgrade the server until the new CLI has been rolled back.
Size fields measure compact JSON, not token or context usage. Outside
canary, the result stays full-reconciliation and preserves existing full status/repository
checks. A bounded `--canary` response includes `audit_status` so its change-only payload can be
compared with the same wake's complete observation.

`next_wake` uses five minutes for a new writer confirmation/progress event, pickup candidate,
new owner question or flag, and other actionable signals. Stable open work instead receives a
progress/stall audit at most every 30 minutes; empty idle queues retain the existing
5/10/30/60/120-minute ladder. Each heartbeat declares its next wake; the server sets `stale_at`
to at least the later of 15 minutes or that declared interval plus 10 minutes of grace. Thus
quiet open work remains live through its 30-minute audit wake. Reinforcement, shift rotation
and the 24-hour owner-question escalation continue to bound the next wake.
`wake_gate.model_action_required` is false only when
an approved canary has an unchanged briefing and no audit or reinforcement due. It avoids
repeating Captain analysis between audits, but the native scheduled wake may already have invoked
the model; keep model-call counts distinct from deterministic API polling performed by the
client. A heartbeat never establishes native-session liveness.

Use the [wake procedure](../phalanx/prompts/wake.md#revisioned-briefings) for safe acknowledgement
and rollback. Retain the sample IDs or manifest digest/count, workload strata (runnable,
waiting/unchanged, stall/recovery), window, runtime, model/routing and audit policy. Compare
status/briefing bytes and actionable versus unchanged wakes alongside exact-session context-size
distribution, model calls, cached reads/writes, new input/output tokens, and billed units only
when the runtime directly reports them. Missing telemetry is unknown, not zero. Also compare
trigger-to-action and runnable-to-progress/delivery latency, stall detection/escalation and safety
outcomes. Historical or unmatched samples are context only, not a baseline or savings result.
Retain full audits through the canary; roll back to full-status behavior if matched evidence does
not show reduction while preserving delivery, stall and safety behavior.

## Provider quota monitoring

Each Captain can report remaining quota for its own dispatch scope: the `runtime` and
optional `account` from its shift config. Phalanx records only what a supported provider
source reports and never estimates quota from tokens, history or billing multipliers.

| Runtime | Supported source | Report with |
| --- | --- | --- |
| Codex | App-server [`account/rateLimits/read`](https://developers.openai.com/codex/app-server/) for the account the local Codex CLI is signed into; verified with codex-cli 0.87.0 | `phx shift quota --captain CAPTAIN --codex-app-server` |
| Copilot SDK or CLI runtime | [`account.getQuota`](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing) result, saved as JSON by the runtime agent | `phx shift quota --captain CAPTAIN --copilot-quota FILE` |
| Copilot App, or any runtime without one | None | `phx shift quota --captain CAPTAIN --unavailable "REASON"` |

The Codex collector starts `codex app-server`, initializes it, calls only
`account/rateLimits/read` and exits; it starts no thread and reads no history. Each primary
or secondary window becomes a bucket such as `codex.primary` with its window length and reset
time, and remaining is exactly `100 - usedPercent`. Credit balances are not monitored. Set the
Captain's `account` to the account that CLI is signed into; if the Captain's runtime uses a
different account, report `--unavailable` instead. `--codex-rate-limits FILE` accepts a saved
`account/rateLimits/read` result. For Copilot, each `quotaSnapshots` entry becomes a bucket
with its remaining percentage, used and entitled requests and reset date; an entitlement of
`-1` is unlimited and has no remaining percentage. The Copilot App gives its Captain no
supported quota tool, so the App reports unavailable rather than attaching to App internals.

`phx shift quota` sends the observation to `PUT /v1/captains/{id}/quota` with the runner
token. Only an active Captain with a runtime scope can report, and an observation older than
the stored one is refused. Observed snapshots need one of the two verified sources above with
its provider and at least one provider-reported bucket; unavailable ones need a reason and no
buckets. A saved result file is dated by its modification time, so an old file reports stale. Report on every wake, including while paused,
so a quota pause lifts after the provider resets.

Dispatch settings and muster status list the latest observation per scope as `quotas` and
`dispatch_quotas`, with `observed_at`, `age_seconds`, `stale` after 60 minutes and any
`applied_pause`; `shift status` lists `dispatch_quotas`, and the Scribe settings panel shows
each scope's buckets and observation age. Unavailable scopes are labeled as having no supported
source. An owner threshold can [pause a scope before its quota runs out](work-items.md#pause-before-quota-runs-out);
without a supported source, exhaustion is handled reactively.