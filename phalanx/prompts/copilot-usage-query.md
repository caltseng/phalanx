- Active writer: from `work status`, use `writer.session_id` and the `window_start`
  of `usage.acquisition_error` or `usage.snapshot`, in that order. If neither
  exists, use `writer.created_at`. Use current UTC as the cutoff.
- Captain: use the ownership values from [usage backfill](cleanup.md#non-blocking-usage-backfill),
  including the recorded `ended_at` cutoff. For an explicit reconciliation of an unavailable
  record, use the stored unavailable observation's `window_start` and the writer's `ended_at`.

Run this exact `session_store_sql` query with `source: "local"`. Replace
`<session-id>`, `<window-start>` and `<cutoff>` with those verified values.
Keep the exact session ID and event window even for sessions older than seven days.
Format both timestamps in UTC with six fractional digits (for example,
`2026-01-01T00:00:00.123456Z`); preserve the instant exactly.

```sql
SELECT s.id AS session_id, s.created_at AS session_created_at,
       '<window-start>' AS window_start, '<cutoff>' AS cutoff,
       MAX(e.created_at) AS last_event_at, COUNT(e.session_id) AS events,
       COUNT(e.input_tokens) AS input_tokens_events, SUM(e.input_tokens) AS input_tokens,
       COUNT(e.output_tokens) AS output_tokens_events, SUM(e.output_tokens) AS output_tokens,
       COUNT(e.cache_read_tokens) AS cache_read_tokens_events, SUM(e.cache_read_tokens) AS cache_read_tokens,
       COUNT(e.cache_write_tokens) AS cache_write_tokens_events, SUM(e.cache_write_tokens) AS cache_write_tokens,
       COUNT(e.reasoning_tokens) AS reasoning_tokens_events, SUM(e.reasoning_tokens) AS reasoning_tokens,
       COUNT(e.total_nano_aiu) AS credit_events,
       CASE WHEN COUNT(e.total_nano_aiu) = COUNT(e.session_id) THEN SUM(e.total_nano_aiu) END AS total_nano_aiu
FROM sessions s
LEFT JOIN assistant_usage_events e
  ON e.session_id = s.id
  AND e.created_at >= s.created_at
  AND substr(e.created_at, 1, 19) || '.' ||
      substr(CASE WHEN substr(e.created_at, 20, 1) = '.'
             THEN rtrim(substr(e.created_at, 21), 'Z') ELSE '' END || '000000', 1, 6)
      BETWEEN substr('<window-start>', 1, 26) AND substr('<cutoff>', 1, 26)
WHERE s.id = '<session-id>'
GROUP BY s.id, s.created_at
```

Save only the returned aggregate row as a JSON object outside the checkout. Add
`source_version` from the App's build information, or `"unknown"` if it is not exposed.
Keep each counter's event count and sum unchanged. A sum with fewer measured events than
`events` is only a subtotal; zero measured events yields a null sum. The CLI sends the counts
and keeps incomplete counters out of totals. Report credits only from the returned complete
provider total; do not copy billing multipliers or substitute zero for unavailable credits.
Follow [the reconciliation instructions](cleanup.md#non-blocking-usage-backfill) rather than
resubmitting a previously rejected request.
