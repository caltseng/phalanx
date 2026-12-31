# Hosted Cloud Run scale-to-zero plan

Proposal, not deployment instructions. Today the [bootstrap](cloud-run-bootstrap.md)
requires always-allocated CPU and a warm revision. Keep one public Go service,
Cloud SQL PostgreSQL 17, the current API and local execution model. Change **how
durable work wakes up**, not who owns it. No new worker service. The gates
below do not authorize infrastructure, IAM, schema or production changes.
See the [maintenance rollout runbook](cloud-run-maintenance-rollout.md) for the
offline declaration, observation and rollback procedure.
The server's opt-in modes are documented in the
[maintenance receiver guide](../server/README.md#maintenance-receiver); hosting
defaults are unchanged.

## Baseline first

Before building, measure representative warm operation and define the minimum
worthwhile net saving and maximum latency regressions. Repeat for equal time
and equal useful work with real polling cadences, normal board usage, idle
periods and bursts. Include five-minute sweeps (288/day), cold-start audits,
startup/shutdown and request CPU/memory, Tasks attempts, Scheduler, logs and
egress. Show gross and incremental billed costs after shared free-tier usage;
report fixed Cloud SQL and backup costs separately and include them in totals.
Require meaningful net savings in normal use, not just a synthetic zero.

## Implementation slices

1. **Extract bounded maintenance in Go.** In `server/internal/application`
   reuse `lifecycle.go` and `refresh.go` from both the existing `background.go`
   loops and a request-driven pass. Keep loops as default (SQLite, standalone
   PostgreSQL and existing containers). Add explicit external mode only for
   PostgreSQL containers in `server/cmd/phalanx-server/main.go`; reject partial
   configuration. Skip both loops there and still complete `jobsDone`. Do not
   depend on timers, deferred work after HTTP return, or SIGTERM for progress.
2. **Add one protected POST and wake adapter.** Use Cloud Tasks for prompt
   delivery to `/internal/maintenance` on the stable HTTPS service URL. A
   separate Cloud Scheduler job POSTs directly every five minutes (UTC) even
   if task creation or delivery failed. No item data or commands in either
   request. A wake means inspect the database, not execute a supplied action.
3. **Wire every producer, then switch the hosted deployment** as described
   below. Keep current behavior until recovery and cold-start gates pass.
   Update configuration, architecture, bootstrap, deployment and container
   guides with the implementation; keep the operational default explicit.

## Durable work and delivery contract

SQL remains the outbox. In `server/internal/sqlstore` expose a read returning
`MIN(due_at)` over non-null `report_finalizations` plus `HasDependencyJobs()`.
No full queue scan in the request path without checking query plans at scale.
Use the existing store and transaction isolation, never hold a DB transaction
or connection while contacting Google. Preserve workspace and actor attribution.

- `lifecycle.go` inserts due zero on entry into pending output. Keep fresh
  inline phase two, keyed replay and pending receipt semantics. Preserve
  savepoint rollback, intent/version checks, single final output, history and
  deletion in one transaction. Recognized failures schedule Unix seconds
  +2, +4, +8, +16; failure five sets NULL (visible stall, owner retry only).
  `RetryFinalization` resets failures and due to zero. Infrastructure errors
  outside the recognized `FinalizationFailure` path must not consume domain
  retries. Dispatch pause does not stop maintenance.
- `refreshDependents` runs inline from lifecycle evidence changes (including
  finalization), `Rerun` in `steering.go` and the `WriterCapacity` handoff
  in `writers.go`. Keep the first 32 and the 33rd-row
  lookahead; preserve upstream cursor replacement/deletion, nanosecond ordering
  and queued-only updates. Keep `StartReconciliation` cancellation backfill
  before serving. Empty audit cursor means start, NULL means complete.
  Preserve local startup behavior. In external mode resume existing pages,
  but initiate a full audit once per **logical rollout or restore**, not
  per replica. Supply a monotonic rollout epoch through reviewed deployment
  automation (including subsequent upgrades), not a manual step per boot.
  Record the epoch in the control row atomically with
  starting the first page; never rewind an active cursor or let an older
  revision reset the epoch. If a newer epoch arrives mid-audit, finish and
  then scan from the beginning for that epoch. Require a fresh epoch on
  restore/repair and test detection of stale waits behind the old cursor.
  Confirm this covers all supported repair events before dropping per-boot
  rescans; ordinary mutations still refresh transactionally.
- Collect a request-scoped dirty hint at SQL writes to enqueue, retry, record
  a future failure or leave a refresh/audit cursor. After transactions and
  inline work, **before the first response write**, re-read committed work if hinted, even on a
  later error. A rollback may cause a harmless extra read. In external mode
  carry a startup hint into the first admitted request, including a health
  probe. If that request is maintenance, its own scan covers startup; a stale
  task that performs no drain instead checks for work through coalesced
  reservation without claiming the stale generation.
  Consume the hint once, safely across concurrent requests. Startup without
  a request relies on the sweep. Cover nested MCP dispatch and operator mutations;
  a `defer` after `route.serve` is too late. Do not buffer streaming reads.
  Budget one second total for ordinary hint lookup and create, log failures
  and preserve the committed API response;
  the independent sweep covers death between commit and enqueue.
- A pass runs up to 32 due attempts and one upstream and one audit page,
  checking its time budget between units. Recheck eligibility inside each
  write. Always re-read remaining work, even after an apparently empty pass.
  Request immediate delivery for any cursor or due work, otherwise the
  earliest future due time, otherwise stop. Never sleep until due.
  Suppress ordinary producer hooks inside the drain.
- Return 204 only on successful processing and successful required handoff
  (including a persisted domain retry or stall); return non-2xx for transient
  store or handoff failures so transport retries apply. Bound queue dispatch,
  concurrency and backoff; do not fork immediate retries on errors. Alert on
  repeated failures, oldest overdue work, stuck cursors and missed sweeps.
  Operators can run the Scheduler job on demand; inspect backlog before replay.

### One outstanding wake per maintenance scope

Use minimal persisted coordination alongside the existing SQL jobs, not
one chain per producer. For the current database-wide drain, add one control
row in a rollback-safe additive PostgreSQL migration and append the migration
ledger entry. Keep per-workspace work and attribution scoped; if drains are
partitioned, partition coordination identically. No local cloud dependency.

1. Under existing write admission, recompute the desired time from SQL.
   Keep an equal/earlier outstanding wake or an unexpired in-flight drain.
   Otherwise reserve a fresh random generation and deadline in the row,
   commit, then `CreateTask` using that generation as task ID and an opaque
   correlation header. An earlier deadline supersedes a later pending wake;
   tasks are immutable. Never reuse names across generations or restores.
2. After OIDC validation, only the task identity with the current generation
   may claim it. Atomically mark running with a fresh attempt fence and a
   45s expiry beyond the 30s handler budget. Stale tasks and overlapping
   duplicates return 204 without spawning successors. On retryable failure
   release the matching claim back to pending before returning non-2xx;
   recover abandoned claims by expiry. Check the fence in each write.
3. Finish by checking the attempt fence, rescanning **and** clearing or
   reserving the successor in one write transaction. Thus racing producer
   commits are seen by the drain or by their own subsequent hint. A late
   response cannot clear newer state. Retry ambiguous creates with the same
   generation; [ALREADY_EXISTS](https://docs.cloud.google.com/tasks/docs/reference/rest/v2/projects.locations.queues.tasks/create)
   can mean a deleted task, not proof of delivery. On failed handoff keep
   the reservation recoverable: record creation as unconfirmed until a
   matching acknowledgement. Allow one creator at a time with a short
   expiring claim; a later hint or redelivery can retry that unconfirmed
   create, but a predecessor must not drain a newer generation.
4. The Scheduler identity bypasses pending reservations, **not** live claims:
   on due work take a fresh fenced claim and drain directly, even after lost
   creates or exhausted retries. Repair expired claims and rearm missing
   future work; an empty sweep clears obsolete state and creates nothing.
   Producers can supersede an overdue lost reservation after a bounded grace
   (start at 60s). Rotate generation on recovery, including restore before
   accepting old deliveries. The generation is correlation, never authority.

### Failure and timing gates

Keep PostgreSQL's advisory write lock and due/cursor checks inside transactions.
`ProcessFinalizations` currently loops over a whole selection; make it yield
between attempts. Reserve progress for both refresh kinds even under continuous
report load, and attempt independent classes when one errors. For example,
start with 30 seconds per handler including authentication, reserve the final
5 for scan/handoff, stop admitting units before their transaction budget
no longer fits. Start with 60-second Tasks and Scheduler deadlines, verify
Cloud Run timeout covers cold start and handler, and tune from measurements.
Start the queue at one concurrent dispatch, five per second, exponential
backoff from 1 to 60 seconds and ten attempts; configure Scheduler retries
explicitly. Queue limits do not serialize other callers. On exhaustion the
next sweep still reads SQL. If Tasks is down, each sweep must still process
a page, even when successor creation fails. Alert after two missed sweeps
or ten minutes without progress; surface persistent poison rows for repair,
never silently mark them complete.

In `httpapi/http.go` dispatch detaches caller cancellation. Apply a real
handler deadline under `Operations`, retain both admission checks and stop
starting units on shutdown. A timeout need not stop the previous attempt.
Exercise overlapping retries, cancellation during SQL and after commit,
and the container's eight-second drain, one-second pool close and ten-second
TERM window. Reconcile uncertain mutations from receipts/current state.

## Trust and operations

The service allows unauthenticated invocation. In `server/internal/httpapi`
verify Google-signed OIDC ID tokens in the application with a maintained
validator, trusted issuer and rotating keys, expiry, exact configured audience
and pinned service-account subjects. Reject missing/invalid tokens, owner,
runner, writer, browser and intake credentials, spoofed task headers, other
methods and payloads. Never infer audience from Host. No public fallback,
redirect or sensitive logs. Keep admission, bounded contexts and shutdown
handling. Disable the route outside configured mode.

Use the canonical `run.app` service origin as audience, not the task path,
tag or mapped domain. Require an intact `Authorization: Bearer` token;
do not rely on `X-Serverless-Authorization` (signature removed). Prove both
real senders work through public ingress, including key rotation and failure
closed on verification errors, before cutover. Keep the route out of MCP
and ordinary credential dispatch. A valid replay can only run a bounded pass.

Enable Tasks and Scheduler APIs, provision a regional queue and dedicated
same-project task and scheduler identities. Use explicit audience, protect
impersonation, retain Google service-agent roles, grant runtime only enqueue
on that queue and actAs on the task identity; scheduler setup needs actAs on
its identity. Keep deploy and database privileges separate. Use runtime ADC,
not stored keys. Verify service invocation permissions for both identities;
they do not secure a path on a public service. Pin project/location/queue,
target origin, audience and identities in deployment configuration. Update
`server/go.mod`, `go.sum` and `third_party` for the offline Docker build.

Google contracts: [billing](https://docs.cloud.google.com/run/docs/configuring/billing-settings),
[minimums and tags](https://docs.cloud.google.com/run/docs/configuring/min-instances),
[container lifecycle](https://docs.cloud.google.com/run/docs/container-contract),
[ID tokens](https://docs.cloud.google.com/run/docs/authenticating/service-to-service),
[Tasks deadlines](https://docs.cloud.google.com/tasks/docs/reference/rest/v2/projects.locations.queues.tasks)
and [Scheduler authentication](https://docs.cloud.google.com/scheduler/docs/http-target-auth).

## Cold-start and client parity

Measure from zero through PostgreSQL open/schema checks and reconciliation
**before listen**, including simultaneous starts against a large restored
database. Keep the 4s acquisition, 2s lock, 5s statement and 6s container
transaction limits under test. Check pool capacity across overlapping
revisions (default 8 per process plus admin and reserve). Do not hide slow
startup by serving before reconciliation or by blindly retrying mutations.

- Check `phalanx/api_client.py` (30s default; CLI paths also use 10s),
  15s deploy probes and actual shorter callers. Preserve the single narrow
  busy retry, idempotency keys and unknown-outcome reconciliation. Exercise
  429/503/504, disconnects, fresh and replayed receipts, MCP, OAuth callback,
  viewer/owner boundaries and writer-scoped requests after instance replacement.
- Scribe refreshes every 15s; `phalanx/reconciler.py` defaults to 120s
  between passes with 60s heartbeat cadence during long checks. Count
  Captain wakes, keeper, scout and uptime traffic too. Do not turn these
  clients into required maintenance drivers. Preserve actual fences: scout
  claims expire after 10 minutes, Captain freshness uses a 15-minute floor
  and scheduled wake plus 10 minutes (30-minute handoff grace), reconciler
  staleness is 15 minutes. Neither cold HTTP failure nor stale heartbeat
  authorizes replacing a live writer. Test expiry boundaries and recovery,
  not a fictitious periodic writer lease.

## Rollout and acceptance

The Linux **Container lifecycle** CI job runs external maintenance in the
read-only API image with a test-only PID 1 executable, clock, signing keys,
and queue. Its logs report Compose-to-listener and TERM/KILL timings. The
test checks graceful handoff during an interrupted commit, rollback after
KILL before commit, and sweep recovery after KILL between commit and queue
confirmation. It observes report and history effects in disposable PostgreSQL
without ordinary HTTP traffic after the first external start. This is not a
substitute for the restored-database and staged revision checks.

- Extend Go background, finalization, dependency, HTTP and container tests
  and `tests/test_postgres_http.py` with no ordinary traffic. Exercise >64
  dependents, multi-page startup audits, changed evidence mid-page, >32
  reports, future-only retries, stalls/owner retry, pause, replay, competing
  replicas, lost creates, duplicate delivery, TERM/KILL and restart at commit
  boundaries. Verify actual SQL convergence and single report/history effects.
  Retain existing local idle-worker tests, notably the kill/backoff and
  mid-refresh case and `server/containers/test_acceptance.py`. In external
  mode drive only maintenance HTTP with an independent fake clock/dispatcher;
  inspect SQL without waking the API. Verify no early retry, stale dependency
  release at claim, starvation, or unbounded duplicate chains.
- Burst 1,000 concurrent hints for one future deadline, advance it once,
  duplicate deliveries and delay one drain. With successful creates require
  one live reservation, at most two initial queued tasks (one superseded),
  one successor per productive page, zero successors from stale/empty
  deliveries and zero queue depth after quiescence and the last deadline.
  Record retries separately under lost responses and killed claimants.
  Force cold replicas between pages on a large quiet database; count rows
  scanned, SQL time and wakes across repeated sweeps. Require convergence,
  one full scan per epoch, no scan restart on an empty sweep and no self-wake.
- In isolated staging with real IAM, Tasks, Scheduler and Cloud SQL, compare
  with warm baseline. Exercise denial cases, cold authenticated and public
  paths, Scribe sign-in, CLI, Captain, writer and reconciler, scout expiry,
  recovery and deploy probes. Test sign-in started on revision A, callback on B and session reuse
  after rollback on the same origin with unchanged client, redirect and
  session secret. Verify invalid state and disallowed identities still fail.
  Measure startup, latency, DB connections, dispatch lag, oldest work,
  request sources and billed time. Disable fast
  delivery and demonstrate recovery by the next successful sweep plus drain
  time. A five-minute fallback is degraded service, not a hard deadline.
  Require zero lost/duplicate effects, no false takeovers or client timeouts
  across repeated cold-start trials, and compare p95 due-to-start and
  dependency convergence to today's 1s report and 50ms busy/500ms idle
  refresh loops. Set acceptable regression limits from baseline **before**
  cutover. Isolate a staging-only no-poller/no-sweep window to observe zero
  total instances, then re-enable the sweep and measure realistic residency.
- Under separately authorized change control, pause automatic deploys, record
  previous digest, revision, service settings, traffic, tags and backup.
  The current workflow only declares Google sign-in changes. Use a reviewed
  one-time configuration change while paused, not an ordinary image push.
  Extend the deployment declaration narrowly for the audit epoch and test
  rejection of unrelated drift in `tests/test_cloud_run_deploy.py`.
  Apply and verify the additive migration through
  the [upgrade procedure](deployment.md#standing-authority-for-compatible-upgrades).
  First serve a compatible warm revision with loops and protected receiver
  enabled but producers off. Prove both senders against that stable route
  before any producer-enabled tagged revision starts. Support this explicit
  transition mode; reject producer-only configuration. Provision paused
  wake resources before testing, then external mode while warm (activate both wake
  sources at traffic switch and force an initial sweep), then
  request-based billing (`--cpu-throttling`) with automatic scaling, service
  minimum zero and no positive revision minimum. Preserve max instances,
  concurrency, Cloud SQL connection headroom and authentication. Check tagged
  revisions too: `--min=0` alone does not clear `--min-instances=1`;
  remove obsolete tags that pin warm revisions. Check service and revision
  settings separately. Preserve no-traffic digest and schema checks, backup,
  health/401/optional credential probes, one 100% traffic target and tag cleanup.
  A tagged candidate shares production SQL and can run startup reconciliation;
  never point production tasks at its temporary URL. Verify live settings before resuming
  automation; do not bypass `.github/workflows/deploy.yml` or
  `scripts/cloud_run_deploy.py` drift checks. Observe the next compatible deploy.
- Roll back on lost progress, auth failures, duplicate effects, unacceptable
  latency or saturation: restore warm CPU and minimum one with the known
  loop-enabled image/config, route traffic back, verify durable backlog
  drains, then pause external producers/queue and account for outstanding
  tasks. Traffic rollback alone does not revert service-level configuration.
  No data reset. Rehearse rollback before production.

Scale-to-zero is eligibility, not a promise of no resident instances.
Scheduler, active clients, open boards, monitors and public traffic can keep
instances warm. Measure a quiet window separately from normal use; don't
weaken liveness checks to manufacture savings.
