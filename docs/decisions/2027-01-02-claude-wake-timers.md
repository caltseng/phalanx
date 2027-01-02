# Claude Captains match one wake timer to the server's backoff

A Claude Captain keeps one scheduled task and [matches it to `next_wake.minutes`](../claude-code.md#match-the-wake-timer) instead of always waking every 5 minutes. Each schedule is shorter than the wait because Claude Code can run a task late by half its period. Waits under 30 minutes, including the 10-minute step, stay at 5 minutes to avoid extra timer changes. Quiet open work follows the shared 30-minute audit.

Decided by: Writer (item 92a67a8e)
