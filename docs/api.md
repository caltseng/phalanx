# API reference

Queue state is HTTP-only. Contract: [`/openapi.json`](../server/internal/httpapi/contract-docs/openapi.json),
[`/docs`](https://phalanx.main-branch.com/docs), `/redoc`. [Validation](../server/internal/contract).

Exempt routes: `GET`/`HEAD /`, Scribe (`/operator/`, `/operator/queue`, `/operator/history`,
`/operator/items/{item_id}`, `/operator/executions/{execution_id}`, `/operator/assets/*`),
`/favicon.ico` (alias of `/operator/assets/landing/favicon.svg`), [`/mcp`](chatgpt-dispatch.md),
`/.well-known/oauth-protected-resource[/mcp]`, and contract pages (including `/docs/oauth2-redirect`).
Tests require all other routes in the spec.

## Roles and authentication

| Role | Credential | Scope |
| --- | --- | --- |
| Owner | Owner bearer token, or a [Google browser session](#scribe-google-sign-in) | Intake, steering, replies, cancellation, settings and Captain removal |
| Runner | Trusted runner token | Captain registration/heartbeat, writer registration, reconciler observations and source-issue closures, flags and session-archive records |
| Writer | Scoped writer token from the item's Git directory | Its own binding, attempts, progress, capacity, review and results only |
| Viewer | Google session for an email in `PHALANX_GOOGLE_VIEWER_EMAILS` | Board reads only; other routes return 403 `Read-only viewer access` |
| Intake | Google access token ([ChatGPT dispatch](chatgpt-dispatch.md)) | Repositories, item create/read, owner inbox and replies only |

`GET /v1/writer` (`phx work status`) lists only the writer's direct `checked_in` dependencies in
`check_in_receipts`: upstream ID, PR URL, merged head, merge commit, and latest independent
verdict/reviewer for that PR and head. Unknown evidence is `null`. `verified` requires a
recorded merge and exact-head `APPROVE`. Receipts neither prove review timing nor change
eligibility or grant upstream timeline access.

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

Send `Idempotency-Key` with retryable mutations. The same validated request, key and
operation scope replay the original bytes, even after upgrades; a changed request returns 409.
Report receipts hold the finalized response or, if inline finalization couldn't reach storage,
the committed pending snapshot. Read the execution for later finalization.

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
execution from a closed one and keeps the item's output type. If a registered repository
isn't ready for pickup, the execution stays queued. See
[intake routing and pickup blockers](direct-path.md#intake-routing-and-charter-lanes).

See [issue closures](work-items.md#source-issue-closure).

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

See [delivery results](writer-operations.md#delivery-results).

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

See the [independent review API](writer-operations.md#review-api).

## Captains

`GET /v1/captains/current` requires one live, active registration globally, or within the
exact provider-scoped `session_ref` query. Verify the destination natively; the snapshot is
not proof or a lease. Stale registrations are diagnostic only. Invalid queries never
fall back to global lookup.

Owner-authenticated `POST /v1/items` needs no Captain binding. Reuse one key and payload
for [local pickup and shared-queue fallback](direct-path.md#captain-and-delegated-intake).

The server keeps the greatest reported Captain `compaction_count`; omitting it or sending
`null` preserves it.

Captain reads expose `runtime` and `machine_name` (via `pickup.machine_name`).
`pickup.workspace_read_only: true` permanently disables new reservations, not Scout or nonce replay.

### Captain workflow reinforcement

Captain responses expose `reinforcement.interval_seconds` (from registration) and
`max_wake_seconds`. Older servers use `reinforcement.interval_minutes`; clients cap
backoff at their last local step when the server omits its cap.
A wake returns the canonical workflow when an interval is due. Acknowledgement
(`PUT /v1/captains/{id}/reinforcement`) only moves forward: it refuses future intervals
(409), and late or duplicate acknowledgements cannot undo progress. Heartbeats never
acknowledge reminders, and missed intervals coalesce on the next wake.

### Cancelling prerequisites

`POST /v1/items/{item_id}/executions/{execution_id}/cancel` rejects a cancellation
with `409` and the affected open dependent IDs unless it names one disposition:
`drop_dependent_edges: true`, `superseded_by: ["replacement-id"]`, or
`cascade_cancel: true`. Supersession keeps each removed edge's milestone and
requires all named replacements. It rejects dependents that have already left
the queue and draft-only replacements that cannot satisfy the required PR
milestone. Cascade requests normal cancellation recursively;
writer stop confirmation and disposition report finalization still apply. The
disposition and cancellation intent commit together. Drop and retarget requests
do not rewrite dependents with an in-flight stop or final output; let those
settle first or choose cascade cancellation.
Cascade leaves existing stop intents and pending outputs intact while continuing
through their open dependents.

The open operator execution list exposes `stranded_dependencies` when a prerequisite
can no longer reach the requested milestone, including when its primary PR merged
into the wrong branch for check-in. Executions already stopping or finalizing do not
report stranded edges of their own. Captain status and wake output expose these as
`required_dependency_actions`, which clear when the live edge is repaired.

## Removing obsolete Captain registrations

Removal hides an ended registration from lists, routing and Scribe, retaining its row,
history, successors and archive-safety evidence. The owner attests that an exact-identity
native lookup returned `archived`, `deleted` or `not_found`; the API doesn't call the
runtime. Stale heartbeats, Ended state, missing inventory, authentication errors and
unknown results aren't proof.

Removal returns 409 unless the registration is ended, `expected_heartbeat_at` still
matches, and no open writers or launch intents remain. Evidence must be at most five
minutes old and at most 60 seconds ahead of the server clock; stale and future-dated
observations return distinct 409 messages. Bare-UUID references require `archived` or
`deleted` evidence naming the UUID and runtime. Never guess the runtime or rewrite the
registration. Replays return the original immutable receipt. See
[retirement](direct-sessions.md#retiring-stale-captain-registrations) to end stale registrations.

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

With `kind=closed`, `closed_view=awaiting_merge` selects ready handoffs with an
observed open primary PR; `closed_view=recent` selects the rest. Cursors are
view-specific. Omit `closed_view` for full history.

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
