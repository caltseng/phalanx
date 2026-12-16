# API reference

Queue state is HTTP-only. See `/openapi.json` ([source](../server/internal/httpapi/contract-docs/openapi.json)),
[`/docs`](https://phalanx.main-branch.com/docs), and `/redoc` for paths, fields and schemas.
Validation lives in [`server/internal/contract`](../server/internal/contract).

Outside the JSON contract:
`GET`/`HEAD /` (landing page), the Scribe shell pages (`/operator/`, `/operator/queue`,
`/operator/history`, `/operator/items/{item_id}`, `/operator/executions/{execution_id}`),
`/operator/assets/*`, `/favicon.ico` (the bundled Phalanx SVG, also available at
`/operator/assets/landing/favicon.svg`), [`/mcp`](chatgpt-dispatch.md) and `/.well-known/oauth-protected-resource[/mcp]`,
and `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and `/redoc`
themselves. A route test fails if any other route is missing from the spec.

## Roles and authentication

| Role | Credential | Scope |
| --- | --- | --- |
| Owner | Owner bearer token, or a [Google browser session](#scribe-google-sign-in) | Intake, steering, replies, cancellation, settings and Captain removal |
| Runner | Trusted runner token | Captain registration/heartbeat, writer registration, reconciler observations, flags and session-archive records |
| Writer | Scoped writer token from the item's Git directory | Its own binding, attempts, progress, capacity, review and results only |
| Viewer | Google session for an email in `PHALANX_GOOGLE_VIEWER_EMAILS` | Board reads only; other routes return 403 `Read-only viewer access` |
| Intake | Google access token ([ChatGPT dispatch](chatgpt-dispatch.md)) | Repositories, item create/read, owner inbox and replies only |

Successful owner/runner bearer calls refresh the acting Captain's `heartbeat_at`
once it is a minute old, renewing liveness without changing the declared stale window.
`wake_at` advances only on a new wake count. Without it, scheduling starts at registration
(or an earlier heartbeat after clock skew).
Attribution (not authorization) uses
`X-Phalanx-Captain-ID`, `X-Phalanx-Captain-Session` (native reference), or validated
`captain_id` for Captain actions and writer registration/update/withdrawal. Unattributed
calls and ended/removed registrations never renew. `shift status --as-captain ID` attributes
activity; `--captain ID` selects a read subject. `X-Phalanx-Liveness: unconfirmed` preserves
the operation's response; the CLI warns without retrying.

All authenticated roles can read board data (`/v1/operator/*`, `/v1/flags`, `/v1/captains`,
dispatch settings, stored reports). `PHALANX_LOCAL_BOARD=1` also allows tokenless direct
loopback reads with a local Host, and same-`Origin` writes to `/operator/api/*` adapters
using their `/v1` contracts. Other owner routes, including Captain removal, require credentials.
Supplied credentials are always validated. Never enable local mode behind proxies or tunnels
or on shared deployments; see
[the local board](work-items.md#operator-work-board).

Owner-token or session browser writes require same-origin `Origin` and no cross-site
`Sec-Fetch-Site`. Nonbrowser clients without those headers are unaffected.

Intake, rerun, steer, reply and issue-scout settings record the server-derived `actor`:
`google:<email>` for a session or Google token, otherwise `owner` or `local`.
`steered_by` and `answered_by` are separate client fields.

### Scribe Google sign-in

When [configured](google-sign-in.md), a Google session acts as the owner, or as a viewer
for viewer-listed emails, only on requests with **no** `Authorization` header. Any bearer
header is authenticated exactly as before. Roles follow the current allowlists on every
request; removing an email or rotating `PHALANX_SESSION_SECRET` ends its sessions at once.
The callback redirects to `/operator/?signin=<outcome>`; only `ok` sets the session cookie,
and `refused` covers unlisted emails and Google subjects that do not match the pinned one.
Same-origin checks also accept the origin of `PHALANX_GOOGLE_REDIRECT_URL`, so a
TLS-terminating proxy works without trusting forwarded scheme headers.

## Request validation

Validation failures return HTTP 422 with
`{"detail":[{"loc":["body","goal"],"msg":"Field required"}]}`. `loc` starts with `body`,
`query`, `path` or `header`, followed by field names and list indexes; malformed JSON and
decoded U+0000 anywhere in the body use `loc: ["body"]`. Display `msg`; don't depend on its
wording. Errors never echo request input.

Timestamps are RFC3339 with a timezone, in years 0001-9999. Date-only, naive and numeric
timestamps are refused, as are integers with whitespace, underscores or decimal points.
Unsupported methods return 405 with `Allow` listing that path's methods.

## Idempotency, conflicts and retries

Send an `Idempotency-Key` header with any mutation you may retry. The same validated
request under the same key and operation scope returns the original response bytes, not a
re-encoding. A different request under that key returns 409. Historical receipts keep
their original canonical form, so old keys still replay after upgrades. When a mutation
finalizes a report inline, the receipt holds the finalized response. If inline
finalization could not reach the store, the receipt holds the committed pending snapshot;
read the execution to observe later finalization.

Storage contention returns 503 with `Retry-After: 1`; retry with the same key. After an
unknown commit outcome, reconcile the original receipt or current state before retrying.
Never replay with a fresh key or version.

Conditional board reads return a weak `ETag` with `Cache-Control: private, no-cache`;
`If-None-Match` with an unchanged token returns 304. Tokens and pagination cursors are
opaque. If a retained cursor is rejected after an upgrade, restart from the first page.

## Version fencing

Every execution carries a `version`, starting at 1. Cancel, rerun, steering, replies and
writer registration name the expected version; a stale version returns 409. Writer results
also name the current `attempt_id` and `stage` and must carry the current writer token.
Writer capacity requests name `expected_revision` from `writer.capacity_revision`.
Display titles have their own `expected_revision`, independent of execution versions.
The server enforces one open writer per execution. See the
[fencing and evidence contract](direct-sessions.md#writer-registration-and-fencing).

## Work items and executions

Intake requires `repository_id` and `goal`. `target` defaults to `checked_in`; explicit
`ready_for_check_in` and `report` targets are preserved. A rerun creates a linked
execution from a closed one and keeps the item's output type. When live Captains exist
but none charters the repository, intake returns `warnings` and parks the execution in
`waiting_for_input` so the owner can extend a charter or cancel.

Steering (`PATCH` on an execution) is allowed only while queued, with these exceptions:

- `target` may switch between `ready_for_check_in` and `checked_in` on active PR work,
  including delivery. Switching to or from `report` is refused, and a completed item needs
  a rerun. The writer reconciles auto-merge with the new target on its next pass.
- `acceptance_criteria` alone may change during `delivery`/`waiting_for_external` with no
  open attempt. This records owner-approved classification; it doesn't advance state,
  replace the writer or authorize merge. See
  [bounded performance work](writer-operations.md#bounded-performance-work).

In a patch, omitted fields keep their values and an empty list clears a list. Display
title edits change no execution, attempt, writer or output and apply to every execution.

Prerequisites name an upstream item and a milestone. A successful claim returns a
`dependencies` snapshot with each upstream's exact revision, stored on the claim event and
returned on claim replay even if the upstream is later rerun. Large fan-outs refresh in
batches, so later dependents can become eligible after the upstream commits.

See [attempt-free delivery results](writer-operations.md#attempt-free-delivery-results).

## Direct writers and dispatch

Captains register writers with the runner token. The server enforces the Total limit and,
for building work, the Building limit, with no caller-supplied limit. Replacing a writer
requires the current writer ID and a stopped attestation. Writers have no timed lease;
lowering a limit never ends writers or revokes allocations. While dispatch is paused, new
registrations, attempts and acquisitions are refused; progress and results are
accepted. [Scoped pauses](work-items.md#pause-dispatch-by-provider), including [exhaustion pauses](work-items.md#report-provider-exhaustion), cover one runtime/account;
[quota monitoring](work-items.md#provider-quota-monitoring) can apply them.

A writer claims its next runnable stage, acquiring Building when needed. When Building is
full it keeps its Total allocation and waits visibly. Capacity requests are idempotent.
A `delivering` request records the reviewed `handoff_head`, and an open PR at a different
head waits with `head_drift` until a superseding head is reviewed or the writer is stopped.
Verified merges release the writer. Eligible waiting PR fixes take Building before new
builds.

The writer binding (`GET /v1/writer`) returns the item's current `context_links` and
`last_reply`. Context is task data, not an authority grant; see the
[worker instructions](../phalanx/prompts/worker.md#task-context). Unbound queued items
expose `pickup`, `wait_reason` and `next_action`. Captain pickup ranks eligible items by
`priority`, then execution age. [Observed usage](usage.md) is display-only and never
affects state or capacity.

For PR work, writer registration accepts `independent_review_charter_revision` (the
validated charter's full digest) to require independent final-head review for the
execution. `GET /v1/writer` exposes the recorded `independent_final_head_review` requirement.
Writer-only `POST /v1/writer/review` takes `expected_version`, `pr_url`, the full `head` SHA,
`reviewer_type` (`agent` or `human`), `reviewer_id`, `independent: true`, `verdict`
(`APPROVE`, `CHANGES_REQUIRED` or `INCONCLUSIVE`), `scope` and `source`. It records the
timestamped attestation, not a GitHub review. The reviewer cannot be a known writer on the
execution, including a replaced writer. Recording a verdict also establishes the requirement.
Use a stable reference to the specific verdict as `source`. Repeating the same source, reviewer,
PR, head and evidence returns the original receipt without changing verdict order. Reusing the
source for different evidence on the same head and reviewer conflicts.

`POST /v1/writer/pre-merge` takes `expected_version`, `pr_url`, `head`, and optional
`require_review` and `auto` booleans. A valid declaration with `require_review: true`
is durable even when the gate refuses the merge. For a required review, only the latest
independent `APPROVE` for the given primary PR and exact head passes; auto-merge is
refused. GitHub protections and exact-head matching still apply at the GitHub write.

## Captains

`GET /v1/captains/current` requires one live, active registration globally, or within the
exact provider-scoped `session_ref` query. Verify the destination natively; the snapshot is
not proof or a lease. Stale registrations are diagnostic only. Invalid queries never
fall back to global lookup.

Owner-authenticated `POST /v1/items` needs no Captain binding. Reuse one key and payload
for [local pickup and shared-queue fallback](direct-path.md#captain-and-delegated-intake).

The server keeps the greatest reported Captain `compaction_count`; omitting it or sending
`null` preserves it.

Captain detail and list reads expose `runtime` and `machine_name` when known.
Heartbeats report the short hostname as `pickup.machine_name`.

### Captain workflow reinforcement

Captain responses expose `reinforcement.interval_seconds` (from registration) and
`max_wake_seconds`. Older servers use `reinforcement.interval_minutes`; clients cap
backoff at their last local step when the server omits its cap.
A wake returns the canonical workflow when an interval is due. Acknowledgement
(`PUT /v1/captains/{id}/reinforcement`) only moves forward: it refuses future intervals
(409), and late or duplicate acknowledgements cannot undo progress. Heartbeats never
acknowledge reminders, and missed intervals coalesce on the next wake.

### Removing obsolete Captain registrations

Removal hides an ended registration from lists, routing and Scribe. Its row, history,
successors and the archive-safety evidence remain. The owner must first look up the exact
chat in its native runtime. Only an authoritative exact-identity result of `archived`,
`deleted` or `not_found` allows removal. Stale heartbeats, Ended state, missing inventory
entries, authentication errors and unknown results don't prove a chat is gone. The API
accepts the owner's attestation; it doesn't call native runtimes.

The registration must be ended with its heartbeat unchanged
(`expected_heartbeat_at`), and it must own no open writers or launch intents, or the
request returns 409. The observation must be at most five minutes old. A bare-UUID
legacy reference needs a positive `archived` or `deleted` lookup naming that UUID and its
runtime, and `not_found` is refused. Never guess a runtime or rewrite the registration.
Repeating the request returns the original immutable receipt.

### Session archival records

Runtime tools archive; the API records verified evidence. Unfinished writers, Captain
handoffs and creator cleanup block archival, including direct Captain alias matches.
Verified `archived` records are immutable and can replace refusals.
See [creator-owned cleanup](direct-path.md#creator-owned-session-cleanup).

## Operator board data

Board lists, overview and groups are read-only projections of persisted state. They
support the ETag reads above. Pages default to 25 entries; `limit` accepts 1-100. Follow
`next_cursor` with the same route and filters until it is null. Pages read live state, so
rows can cross a cursor; refresh from the first page for current order. Filtered pages
inspect at most 2,000 candidates and may return an empty page with a cursor. Group
rollups cover only the returned page (`scope: "page"`).

PR fields and duplicate counts come only from the latest reconciler GitHub observation,
never from a writer's claim. `active_started_at` is the first attempt start; queue time
never counts as active work. Timeline result reasons are derived only from persisted
outcome, check and failure fields, redact credentials and are at most 400 characters. To
correlate an item, read `GET /v1/items/{item_id}` for its current `execution.id`, then
page `GET /v1/operator/executions/{execution_id}/timeline`. Board UI semantics are in
[DASHBOARD.md](../DASHBOARD.md).

## GitHub observations

Only the trusted runner token can post GitHub observations, local-check facts and
reconciler heartbeats. The result API rejects writer-supplied provider facts. See
[reconciliation](direct-path.md#run-the-github-reconciler).
