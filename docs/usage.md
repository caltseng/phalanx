# Observed writer usage

Scribe shows execution subtotals, an item subtotal when other executions contribute sessions,
and expandable session details. Observed duration sums collection windows, not active model time.
Credit subtotals require compatible provider and unit across all sessions. Estimates are labelled;
totals stay provisional until all snapshots reach ownership end without a later acquisition failure.
Credits never derive from tokens. Token totals require source-reported totals for every session;
adding cache or reasoning counters could double-count them. Missing values are not reported.
Writer self-review counts; Captain and shared reviewer time does not.
[Provider quota monitoring](work-items.md#provider-quota-monitoring) is separate.

## Closed executions

Confirm the registered session was created exclusively for this execution and finished its
last turn. Collect before or after archiving. Use the native provider account and a live Captain
authorized for the item's repository.

`--native` selects the usage source from the writer's bound runtime (`work usage`) or the
Captain's configured runtime (`shift usage`). Pass a row file only if that source needs one.
If the runtime has no native collector, submit a verified snapshot with `--file` instead.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native [ROW.json]
```

**Codex Desktop.** Writers submit nothing; ended Codex writers on closed executions appear in
`usage_backfill` until collected. Use an App Server supporting `account/usage/read` with `threadId`.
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
The Captain runs native collection after dispatch, reconciliation, and eligible archival;
a transient native RPC or API failure leaves the entry pending for the next wake.
Captain wake and `shift status --captain <id>` surface up to 100 outstanding `usage_backfill` entries per Captain,
including already archived writers. Use the returned `ended_at` and original `usage_series`
attribution (especially `window_start`), or the writer's `created_at` when there is no series.
If final acquisition is impossible, submit `--unavailable "REASON"`; it preserves any earlier
measured subtotal.

The local query reports provider credits only when every event in the window has a credit
measurement. If a later observation has incomplete credit coverage, the session retains
the earlier quantity with its original cutoff, but it is not counted as a final total.
Scribe shows missing credits as unavailable, not zero.

Each native token counter reports coverage as measured events out of total events in
`snapshot.token_coverage`. Incomplete counters have no value in `snapshot.tokens`;
`subtotal` is only the sum of measured events and is never added to execution or item totals.
The subtotals expose `incomplete_token_sessions` by counter, and Scribe flags incomplete
coverage even when no subtotal is available. Complete credits and token counters can still
be final. A counter that previously had a measurement cannot disappear entirely; new
partial coverage must retain at least the previous measured subtotal and event coverage
where known. Explicit zero coverage is distinct from a measured zero.

To reconcile a final unavailable Copilot record on a closed execution, run a fresh native
query for the uniquely bound session using the unavailable record's `window_start` and
the exact `ended_at`. Use the regular `shift usage` command with `--native ROW.json
--reconcile-unavailable`. It requires complete credits and input/output with explicit
token coverage. The same series and monotonicity checks apply. The session's
`reconciliation` audit retains the superseded failure, the acting Captain, and the
accepted sequence. Repeating the reconciliation does not add usage.

**Claude Code.** Writers run `phx work usage --native` from the worktree at publication or
delivery. Phalanx reads the confirmed session's local transcript under `CLAUDE_CONFIG_DIR` (or
`~/.claude`), counts each assistant message's input, output and cache tokens once, and keeps
only events inside writer ownership. It reports no credits. Separate subagent transcripts are
excluded. These snapshots are provisional like Copilot's and appear in `usage_backfill`; the
Captain finalizes them through `ended_at` without a row file.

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
