# Observed writer usage

Scribe leads with estimated cost, total tokens, models and duration, then token counts with exact
values on hover or focus. Session details expand. Duration sums
observation windows, not active time. Totals stay provisional until all snapshots reach ownership
end without a later failure. Credits require compatible provider and units; estimates are labelled.
Never derive credits from tokens or add cache and reasoning to input/output. Writer self-review
counts; Captain and shared reviewer time does not.
[Provider quota monitoring](work-items.md#provider-quota-monitoring) is separate.

## Closed executions

After the last turn, verify exclusive ownership of the registered session. Collect before or
after archiving using the native provider account and a Captain authorized for the repository.

`--native` selects the usage source from the writer's bound runtime (`work usage`) or the
Captain's configured runtime (`shift usage`). Pass a row file only if that source needs one.
If the runtime has no native collector, submit a verified snapshot with `--file` instead.

```text
phx shift usage --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --native [ROW.json]
```

**Codex Desktop.** Writers submit nothing. Use an App Server supporting `account/usage/read`
with `threadId`. Phalanx reads exact-thread usage and ownership metadata without turn contents.
Unverifiable or missing usage is recorded as unavailable; retry normally or submit a verified
bounded snapshot.

**GitHub Copilot app.** At publication or delivery, load the
[local token query](../phalanx/prompts/copilot-usage-query.md) with `phx shift prompt copilot-usage-query`
and submit its row with `phx work usage --native ROW.json`.
Keep the query's UTC cutoff unchanged on retries. It sets the observation time unless a later
timestamp was already accepted. More than 60 seconds ahead of server time returns HTTP 422.
Writer observations are provisional. At close or next wake, follow `phx shift prompt cleanup`
to finalize through `ended_at`. Wake and `shift status --captain <id>` expose up to 100
`usage_backfill` entries, including archived writers. Keep the original `usage_series` attribution
and `window_start` (or `created_at` without a series). Transient failures leave backfill pending.
Use `--unavailable "REASON"` for impossible acquisition; prior measurements are preserved.

Credits require every event to be measured. If coverage becomes incomplete, the prior quantity
keeps its original cutoff and is not a final total. Missing credits are unavailable, not zero.

`snapshot.token_coverage` reports measured and total events per counter. Incomplete counters
are null in `snapshot.tokens`; their measured `subtotal` never contributes to totals.
`incomplete_token_sessions` and Scribe flag the gap even without a subtotal. Complete credits
and counters can still be final. Partial coverage must preserve prior measured totals and event
counts where known. Zero measured events is not a measured zero.

To reconcile final unavailable Copilot usage, query the closed execution's uniquely bound
session using the recorded `window_start` and exact `ended_at`. Run `shift usage` with
`--native ROW.json --reconcile-unavailable`. It requires complete credits, input/output and
explicit token coverage in the same series. The `reconciliation` receipt retains the superseded
failure, acting Captain and accepted sequence. Repeating it does not add usage.

**Claude Code.** Run `phx work usage --native` at publication or delivery. Phalanx counts
owned messages once from the confirmed transcript under `CLAUDE_CONFIG_DIR` (or `~/.claude`),
including its subagent transcripts. Only numbers and model names leave the machine. A missing or
ambiguous main transcript is unavailable; a missing or unreadable subagent transcript makes
coverage partial. Captains finalize through `ended_at` without a row file.

`total` adds input, output, cache reads and cache writes when every message reports them. Reasoning
is part of output. `model_usage` splits the same counters by agent, model and price class.

## Estimated cost

For Claude Code, the API prices `model_usage` at published API token prices when it is read. This is
an estimate, not a bill or credit, and excludes per-use tool fees. The [price table](../server/internal/application/usage_prices.go)
records its official source and the date it was checked; update all three together. An unknown
model, price, cache lifetime or counter gives a reason instead of an amount.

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
