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

### Completed work with one writer

The Captain can publish usage once the work item is completed and its newly created, exclusive
native session has finished its final turn. Verify it used the registered session and never took
unrelated work or follow-up turns. Take the observation before archiving. Scribe displays it in
the session row, current-execution subtotal and all-executions subtotal.

**Codex Desktop.** Use the same local account and a Codex CLI whose App Server supports
`account/usage/read` with `threadId`. Phalanx uses the exact returned `threadUsage` object and
checks `thread/read` plus the most recent turn's metadata with turn items omitted. It ignores
account totals, consumes no turns and does not resume threads or read local history files.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --codex-app-server
```

A provider billing route may have no thread result. The command records unavailable and can be
retried on a later ordinary observation. If available, credit estimates use the provider's
thread estimate and are labeled estimated. Token counts retain the fields the provider reported
across all breakdown groups. Codex reports lifetime totals. The command re-reads native
metadata after fetching usage and only attributes a quiet thread whose last-activity second
falls entirely within writer ownership. If the final turn or subsequent activity extends past
that boundary, leave usage unavailable or submit a separately verified bounded snapshot.

**GitHub Copilot app.** Verify the actual session through the supported native metadata tool.
Run the following with the App's read-only `session_store_sql` tool, source `local`, using the
confirmed native session ID and its Phalanx writer `ended_at`. Substitute only the verified
values. The recent-session limit is on creation, and the query covers the whole owned interval.

```sql
SELECT s.id AS session_id, s.created_at AS session_created_at,
       '<ended-at>' AS cutoff, MAX(e.created_at) AS last_event_at, COUNT(e.session_id) AS events,
       CASE WHEN COUNT(e.input_tokens) = COUNT(e.session_id) THEN SUM(e.input_tokens) END AS input_tokens,
       CASE WHEN COUNT(e.output_tokens) = COUNT(e.session_id) THEN SUM(e.output_tokens) END AS output_tokens,
       CASE WHEN COUNT(e.cache_read_tokens) = COUNT(e.session_id) THEN SUM(e.cache_read_tokens) END AS cache_read_tokens,
       CASE WHEN COUNT(e.cache_write_tokens) = COUNT(e.session_id) THEN SUM(e.cache_write_tokens) END AS cache_write_tokens,
       CASE WHEN COUNT(e.reasoning_tokens) = COUNT(e.session_id) THEN SUM(e.reasoning_tokens) END AS reasoning_tokens,
       COUNT(CASE WHEN typeof(e.total_nano_aiu) = 'integer' AND e.total_nano_aiu >= 0 THEN 1 END) AS credit_events,
       SUM(CASE WHEN typeof(e.total_nano_aiu) = 'integer' AND e.total_nano_aiu >= 0 THEN e.total_nano_aiu END) AS total_nano_aiu
FROM sessions s
LEFT JOIN assistant_usage_events e
  ON e.session_id = s.id
  AND e.created_at >= s.created_at
  AND julianday(e.created_at) <= julianday('<ended-at>')
WHERE s.id = '<confirmed-native-session-id>'
  AND substr(s.created_at, 1, 10) >= date('now', '-7 days')
GROUP BY s.id, s.created_at
```

Save the single row outside the checkout as a JSON object and add `source_version` with the
actual App build. Do not include prompts, debug logs or any other sessions. If the history has
no such session, leave usage unavailable. If it has no measured credits for some relevant
events, only the eligible token fields are published. Complete `total_nano_aiu` is converted
to GitHub AI credits using the [provider unit](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing).
Account usage, context occupancy and billing multipliers are separate measures.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --copilot-app-session ROW.json
```

These paths check the item, completed execution, unique writer binding, native session
identity and ownership timestamps before posting. The server applies the same trusted
Captain credential and repository scope as manual observations. Use the appropriate signed-in
provider account. No provider account balance or credit conversion from token counts is used. Deploy the
server before using the new acquisition options, which consume binding metadata from the
operator execution timeline.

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

Credits are shown on a completed subtotal with exactly one attributed session as well as
on that session. Multi-session subtotals never add credits. Money is per-source only. Copilot history
`cost` is a billing-multiplier aggregate, **not verified credits or USD**.

A writer credential still ends at delivery. Later in-scope Captain observations may update
only telemetry, with a cutoff within the ended ownership; otherwise leave coverage partial
or pending-final. Usage never reopens work, retains capacity or delays delivery.
