# Observed writer usage

Scribe shows a compact execution subtotal, a distinct item subtotal when other executions
contribute sessions, and expandable per-session details. Observed duration measures the
collection window, not active model time; subtotals add the included session windows.
Credits appear on a subtotal when every included session reports credits in the same
provider and unit. Estimates are labelled as such, and totals are provisional until the
included snapshots reach the ownership boundary without a later acquisition failure.
Credits are never derived from tokens. Scribe only shows a total token count when supplied
by the source for every included session; it never adds cache or reasoning counters to
input/output, which may already include them. Missing values are shown as not reported.
Writer self-review is included. Captain and shared reviewer time is unallocated.
[Provider quota monitoring](work-items.md#provider-quota-monitoring) is separate.

## Closed executions

Confirm the registered session was created exclusively for this execution and finished its
last turn. Collect before or after archiving. Use the native provider account and a live Captain
authorized for the item's repository.

`--native` selects the usage source from the writer's bound runtime (`work usage`) or the
Captain's configured runtime (`shift usage`). Pass a row file only if that source needs one.
If the runtime has no native collector, submit a verified snapshot with `--file` instead.

**Codex Desktop.** Writers submit nothing; completed Codex writers appear in `usage_backfill`
until the Captain collects them. Use a local App Server that supports `account/usage/read` with `threadId`.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native
```

Phalanx reads exact-thread totals and metadata with turn contents omitted. It labels the
provider's credit estimate. It records unavailable if the provider omits thread usage or
metadata cannot prove the last activity fits within writer ownership. Retry at an ordinary
observation or use a verified bounded snapshot.

**GitHub Copilot app.** At publication or delivery, load the
[local token query](../phalanx/prompts/copilot-usage-query.md) with `phx shift prompt copilot-usage-query`
and submit its row with `phx work usage --native ROW.json`.
Keep the query's UTC cutoff unchanged when saving or retrying a row. Phalanx uses that cutoff,
not the submission machine's clock, as the observation time, retaining any later timestamp
already accepted for the same series. The API accepts observations up to 60 seconds ahead of its
clock, so hosts whose clocks run a few seconds fast still submit; later observations get HTTP 422.
Writers' snapshots are provisional. At close or on the next wake, the Captain runs the
native App query through `ended_at` following `phx shift prompt cleanup` and submits the
final snapshot without an owner action.
When dispatch has no capacity to fill, the wake command attempts one eligible native Codex
or Claude Code collection before returning; the Captain processes remaining entries afterward.
Captain wake and status surface up to 100 outstanding `usage_backfill` entries per Captain,
including already archived writers. Use the returned `ended_at` and original `usage_series`
attribution (especially `window_start`), or the writer's `created_at` when there is no series.
If final acquisition is impossible, submit `--unavailable "REASON"`; it preserves any earlier
measured subtotal. Usage never gates archival or delivery.

The local query reports provider credits only when every event in the window has a credit
measurement. If a later observation has incomplete credit coverage, the session retains
the earlier quantity with its original cutoff, but it is not counted as a final total.
Scribe shows missing credits as unavailable, not zero.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native ROW.json
```

**Claude Code.** Writers run `phx work usage --native` from the worktree at publication or
delivery. Phalanx reads the confirmed session's local transcript under `CLAUDE_CONFIG_DIR` (or
`~/.claude`), counts each assistant message's input, output and cache tokens once, and keeps
only events inside writer ownership. It reports no credits. Separate subagent transcripts are
excluded. These snapshots are provisional like Copilot's and appear in `usage_backfill`; the
Captain finalizes them through `ended_at` with:

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native
```

If the transcript is missing or not unique, the snapshot records that reason as unavailable.
Use `--unavailable "REASON"` when final acquisition is impossible.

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
