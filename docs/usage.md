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

**GitHub Copilot app.** The writer prompt includes the
[local token query](../phalanx/prompts/copilot-usage-query.md) and `phx work usage --copilot-app-session ROW.json`
at publication or delivery. Writers' snapshots are provisional. Before archiving, the Captain
uses `phx shift prompt cleanup` to query through `ended_at` and submit the final snapshot.
Captain wake and status surface up to 100 outstanding `usage_backfill` entries per Captain,
including already archived writers. Use the returned `ended_at` and original `usage_series`
attribution (especially `window_start`), or the writer's `created_at` when there is no series.
If final acquisition is impossible, submit `--unavailable "REASON"`; it preserves any earlier
measured subtotal and lets `archive-check` proceed to its other checks. Usage never gates delivery.

The local token query does not measure credits. Scribe shows those credits as unavailable,
not zero. Existing explicitly reported provider credit quantities retain their provenance.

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
