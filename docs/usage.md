# Observed writer usage

Scribe execution details show **Observed usage**, defaulting to writer usage for the current
execution, with a separately labeled all-executions item subtotal. This is optional telemetry,
not an invoice, billing monitor or admission control. Missing values are unavailable, never
zero. Captain/shared reviewer overhead is unallocated, not apportioned to items. Self-review
in the writer's session is already included. Account quota is separate; see
[provider quota monitoring](work-items.md#provider-quota-monitoring).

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
