# Hosted Cloud Run scale-to-zero plan

Proposal, not deployment instructions. Today the [bootstrap](cloud-run-bootstrap.md)
requires always-allocated CPU and a warm revision. Keep one public Go service,
Cloud SQL PostgreSQL 17, the current API and local execution model. Change **how
durable work wakes up**, not who owns it. No schema migration or new worker
service is proposed. Cloud SQL, backups and other fixed costs remain.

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
  must not consume domain retries. Dispatch pause does not stop maintenance.
- `refreshDependents` runs inline from lifecycle evidence changes (including
  finalization), steering and writer paths. Keep the first 32 and the 33rd-row
  lookahead; preserve upstream cursor replacement/deletion, nanosecond ordering
  and queued-only updates. Keep `StartReconciliation` cancellation backfill,
  resume-or-start audit and first page before serving. Empty cursor means
  start, NULL means complete. A cold start may itself leave an audit pending.
- Collect a request-scoped dirty hint at SQL writes to enqueue, retry, record
  a future failure or leave a refresh/audit cursor. After transactions and
  inline work, before returning, re-read committed work if hinted, even on a
  later error. A rollback may cause a harmless extra read. In external mode
  also check once after startup reconciliation before serving. Do not wire
  just one report endpoint or assume a successful inline attempt left no work.
  Bound creation latency, log failures and preserve the committed API response;
  the independent sweep covers death between commit and enqueue.
- A pass runs up to 32 due attempts and one upstream and one audit page,
  checking its time budget between units. Recheck eligibility inside each
  write. Always re-read remaining work, even after an apparently empty pass.
  Queue one immediate successor for any cursor or due work, otherwise one
  scheduled at the earliest future due time, otherwise stop. Never sleep
  until due. Use generated task IDs; duplicates, overlap, early or late
  delivery and response loss must be harmless. Do not coalesce by permanent
  item/task names. Suppress ordinary producer hooks inside the drain.
- Return 204 only on successful processing and successful required handoff
  (including a persisted domain retry or stall); return non-2xx for transient
  store or handoff failures so transport retries apply. Bound queue dispatch,
  concurrency and backoff; do not fork immediate retries on errors. Alert on
  repeated failures, oldest overdue work, stuck cursors and missed sweeps.
  Provide an authenticated manual sweep and inspect backlog before replay.

## Trust and operations

The service allows unauthenticated invocation. In `server/internal/httpapi`
verify Google-signed OIDC ID tokens in the application with a maintained
validator, trusted issuer and rotating keys, expiry, exact configured audience
and pinned service-account subjects. Reject missing/invalid tokens, owner,
runner, writer, browser and intake credentials, spoofed task headers, other
methods and payloads. Never infer audience from Host. No public fallback,
redirect or sensitive logs. Keep admission, bounded contexts and shutdown
handling. Disable the route outside configured mode.

Enable Tasks and Scheduler APIs, provision a regional queue and dedicated
same-project task and scheduler identities. Use explicit audience, protect
impersonation, retain Google service-agent roles, grant runtime only enqueue
on that queue and actAs on the task identity; scheduler setup needs actAs on
its identity. Keep deploy and database privileges separate. Use runtime ADC,
not stored keys. Include dependencies in the repository's offline build.

## Rollout and acceptance

- Extend Go background, finalization, dependency, HTTP and container tests
  and `tests/test_postgres_http.py` with no ordinary traffic. Exercise >64
  dependents, multi-page startup audits, changed evidence mid-page, >32
  reports, future-only retries, stalls/owner retry, pause, replay, competing
  replicas, lost creates, duplicate delivery, TERM/KILL and restart at commit
  boundaries. Verify actual SQL convergence and single report/history effects.
  Retain existing local idle-worker tests.
- In isolated staging with real IAM, Tasks, Scheduler and Cloud SQL, compare
  with warm baseline. Exercise denial cases, cold authenticated and public
  paths, Scribe sign-in, CLI, Captain, writer and reconciler, lease renewals,
  recovery and deploy probes. Measure startup, latency, DB connections,
  dispatch lag, oldest work, request sources and billed time. Disable fast
  delivery and demonstrate recovery by the next successful sweep plus drain
  time. A five-minute fallback is degraded service, not a hard deadline.
- Under separately authorized change control, pause automatic deploys, record
  previous digest, revision, service settings, traffic, tags and backup.
  Stage a compatible warm release, then external mode while warm, then
  request-based billing (`--cpu-throttling`) with automatic scaling, service
  minimum zero and no positive revision minimum. Preserve max instances,
  concurrency, Cloud SQL connection headroom and authentication. Check tagged
  revisions too. Verify live settings and ordinary upgrades before resuming
  automation; do not bypass `.github/workflows/deploy.yml` or
  `scripts/cloud_run_deploy.py` drift checks.
- Roll back on lost progress, auth failures, duplicate effects, unacceptable
  latency or saturation: restore warm CPU and minimum one with the known
  loop-enabled image/config, route traffic back, verify durable backlog
  drains, then pause external producers/queue and account for outstanding
  tasks. No data reset. Rehearse rollback before production.

Scale-to-zero is eligibility, not a promise of no resident instances.
Scheduler, active clients, open boards, monitors and public traffic can keep
instances warm. Measure a quiet window separately from normal use; don't
weaken liveness checks to manufacture savings.
