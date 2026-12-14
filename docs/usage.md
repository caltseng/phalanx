# Observed writer usage

Scribe shows token counts by writer session, execution and item. Available credits appear on
the session and on completed single-session subtotals. Missing values stay unavailable.
Writer self-review is included. Captain and shared reviewer time is unallocated.
[Provider quota monitoring](work-items.md#provider-quota-monitoring) is separate.

## Completed work with one writer

Confirm the registered session was created exclusively for this execution and finished its
last turn. Collect before archiving. Use the native provider account and a live Captain
authorized for the item's repository. Deploy the server before the new acquisition client.

**Codex Desktop.** Use a local App Server that supports `account/usage/read` with `threadId`.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --codex-app-server
```

Phalanx reads exact-thread totals and metadata with turn contents omitted. It labels the
provider's credit estimate. It records unavailable if the provider omits thread usage or
metadata cannot prove the last activity fits within writer ownership. Retry at an ordinary
observation or use a verified bounded snapshot.

**GitHub Copilot app.** In the app's read-only `session_store_sql` tool, choose source `local`.
Substitute the confirmed native session ID and the writer's Phalanx `ended_at`.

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

Save the single aggregate row outside the checkout as a JSON object with `source_version` set
to the app build. A complete cost aggregate converts from nano-AI units to
[GitHub AI credits](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing).
A missing row leaves usage unavailable. Incomplete credits still allow measured token fields.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --copilot-app-session ROW.json
```

## Submit a verified snapshot

Use `phx work usage --file SNAPSHOT.json` while the writer credential is active. To submit from
an in-scope Captain, including after completion, use:

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --file SNAPSHOT.json
```

Match the confirmed runtime and native session ID. Use the [OpenAPI Snapshot schema](../server/internal/httpapi/contract-docs/openapi.json)
for field names, RFC 3339 timestamps, quantities and status values. Submit cumulative snapshots
in increasing sequence. The API replaces previous snapshots and rejects incompatible series.
An ended writer's cutoff must stay within ownership. Mark resets or gaps unavailable with a
sanitized reason. Shared or resumed histories use `session_lifetime` and stay outside subtotals.
Credit and money quantities retain provider provenance. Usage collection never delays delivery.
