# Cloud Run maintenance rollout

The default remains always-allocated CPU, a warm revision and local maintenance
loops. Standalone and SQLite modes are unchanged. This runbook and its offline
planner do not provision resources, enable senders or authorize live changes.

## Staging prerequisites

- Use an isolated project/service and database with representative data, not
  production credentials or tasks. Record the warm baseline, latency
  regression limits and minimum useful savings before proceeding. Rehearse
  the [upgrade and backup procedure](deployment.md#standing-authority-for-compatible-upgrades)
  with the ledger supported by both candidate and rollback images.
- Under separate authorization, enable Cloud Tasks and Scheduler, create a
  regional queue and two dedicated same-project sender service accounts.
  Keep the queue/job paused until the appropriate test or switch. Start at
  one concurrent dispatch, five dispatches/s, 1s to 60s exponential
  backoff and ten attempts (explicitly set retry duration/doublings). Configure
  Scheduler independently for `*/5 * * * *` in UTC with no retries initially;
  an overdue sweep should alert, not produce a second retry stream. Start both
  senders at a 60s request deadline and verify the Cloud Run timeout can cover
  a cold start plus the 30s handler budget.
- Runtime uses ADC: grant `roles/cloudtasks.enqueuer` on just the queue and
  `iam.serviceAccounts.actAs` on only the task identity. Only the authorized
  Scheduler configurator needs `actAs` on the Scheduler identity; retain
  Google's respective service-agent roles. Keep deployment and DB admin
  permissions separate. No keys or new broad impersonation rights. For both
  senders, set HTTP POST with no body to `/internal/maintenance` at the stable
  HTTPS `run.app` URL; use the origin without a path as the OIDC audience
  and pin each account's numeric subject. Do not override the Tasks per-task
  headers, URL or authentication at queue level. Verify invocation works
  through the public ingress; invocation IAM does not protect a single path
  on a public service.
- Before raising a limit, budget concurrent instances across serving,
  candidate and tagged revisions, times the per-process DB pool cap (default
  eight), plus admin/backup traffic and reserve. Watch connection utilization,
  acquisition and lock delays, cold-start time and request latency. Do not
  change max instances, concurrency, authentication or SQL attachment with
  this rollout.

## Guarded phases

Use a fresh, separately approved declaration for each phase. Pause ordinary
deployments and wait for active runs to finish. Save the service and its
100%-traffic revision's JSON, digest, traffic and tags before each phase.
Keep a known-good **loop-enabled** rollback snapshot from before external
mode; the immediate predecessor of request billing also uses external
maintenance and is not the fallback to use if maintenance itself fails.
Keep snapshots private. Use the guarded workflow's schema/commit plan for
an image change. A configuration-only phase can reuse the currently serving
image: the automatic plan intentionally skips that commit. For that path,
pin the serving revision's recorded immutable digest, confirm its build
identity and that both it and the rollback image support the database's
actual ledger, and make no schema changes. In either path, require a
successful backup, deploy a no-traffic tagged candidate, compare its
recorded digest to the pinned digest, run the guarded probes, and remove the
candidate tag after success or failure.

Write a reviewed JSON file containing exactly `phase`, `queue`, `task_identity`
and `scheduler_identity`; the sender fields are `email=numeric-subject` and the
queue is `projects/PROJECT/locations/LOCATION/queues/QUEUE`. Add numeric
`epoch_floor` for each external phase: record at least the highest epoch ever
allocated for this database, including no-traffic or failed revisions, and
read `requested_epoch` in `phalanx.maintenance_wake` (singleton `id=1`). Keep
this high-water mark outside the database so it survives restores and deleted
revisions. Later ordinary deploys advance the epoch automatically above the
serving and latest template values; preserve the high-water record for repairs.

```sh
python3 scripts/cloud_run_deploy.py declare --service service-before.json \
  --before revision-before.json --rollout reviewed-rollout.json --project "$PROJECT" \
  --output declared.json --flags declared-flags
```

That command is a dry run: review `declared.json`, and in an authorized run
consume the NUL-separated revision flags as a Bash array (`mapfile -d '' -t
declared < declared-flags`; pass `"${declared[@]}"`). Do not pass any service
minimum flag to `gcloud run deploy --no-traffic`. Re-read service and revision
settings before acting; stop if they changed, if the deploy template cannot
produce the reviewed revision, or if another rollout is in progress.

1. `receiver-only`: keep warm billing and both minimums unchanged; configure
   the protected receiver, but keep producers off. Tag and probe the candidate
   without changing traffic, then promote it. On staging, prove both real
   senders work through the **stable** route, verify wrong audience/identity
   and anonymous requests fail, and exercise sign-in continuity. For the
   Cloud Tasks probe, use a fresh 32-character lowercase hex task ID that
   does not match a reserved generation; expect a successful no-op in
   receiver-only mode, not proof of external draining. Repeat the
   stable-route verification on the intended service before starting any
   external-mode candidate. Never target a candidate tag with either sender.
2. `external-warm`: keep warm billing and both minimums unchanged; use the
   same proven receiver and senders. This enables producers and turns off the
   local loops. A tagged candidate shares the database and can reconcile or
   enqueue a wake against the stable route before promotion. Coordinate
   activation of the queue and Scheduler at the traffic switch and force an
   initial sweep. Verify in staging that useful work converges with no ordinary
   requests, including with Tasks delivery disabled until the next sweep.
3. `external-request`: only from proven warm external mode, deploy with
   `--cpu-throttling --min-instances=default`. Before changing the service
   minimum, require the candidate digest/revision comparison, tagged probes and
   unchanged service settings with the old revision at 100%. Set service
   `--min=0` separately with `gcloud run services update` under automatic
   scaling, then promote the verified revision. `--min=0` alone cannot clear
   a positive revision minimum. Verify the live service and remove the
   candidate and any obsolete tags on warm revisions. Check again after tag
   cleanup.

For each phase run `config --before REVISION_BEFORE --after REVISION_AFTER
--image DIGEST --declared declared.json` before promotion.
Use `service-config --before SERVICE_BEFORE --after SERVICE_AFTER --serving
REVISION`; include `--declared declared.json` only once the service minimum
change is deliberately applied. Keep the ordinary health, 401 and optional
credential probes both before and after promotion. Confirm the post-switch
revision and tags, stable sender URL, SQL convergence and real cost/latency
before resuming automation. Observe its next compatible deploy to confirm
that it advances the audit epoch without changing billing or sender settings.

## Observe and decide

Alert after two missed successful sweeps, or ten minutes with overdue work
and no forward progress. Use Scheduler attempt logs matched to successful
responses at the stable maintenance route; alert on absence as well as
failed attempts. A successful task request is not a Scheduler success.
Also track task retries/exhaustion, age of oldest queued wake, HTTP
401/403/429/5xx and the server's `Maintenance producer handoff failed` and
`Maintenance wake failed` events (`sweep` distinguishes failures).
Use bounded, read-only PostgreSQL sampling of overdue `report_finalizations`
(`due_at` is Unix seconds; zero means immediately due rather than 1970),
stalled rows (`due_at IS NULL`), pending dependency jobs and audit cursor
progress, plus requested/started epoch and drain expiry in `maintenance_wake`.
Alert on a cursor not advancing over ten minutes while work is due, not mere
presence of a cursor during a healthy multi-page audit. Keep identifiers and
request tokens out of metrics. Review poison rows before retrying; do not
clear a cursor, a lease or a stalled row to silence an alert.

Compare equal useful work and elapsed time: normal clients and polling,
idle windows, bursts, five-minute sweeps (288/day) and cold-start audits.
Track p95 due-to-start, dependency convergence, startup and client latency,
DB connections, billed CPU/memory, Tasks attempts, Scheduler, logs and egress.
Report gross and incremental costs after shared free-tier usage, fixed Cloud
SQL/backup costs separately and the total. Measure an isolated staging-only
quiet window to demonstrate eligibility for zero instances; report normal
residency separately. A five-minute fallback is degraded service, not a
latency guarantee.

## Rollback and restore

Roll back on lost progress, duplicate effects, auth failure, unacceptable
latency or saturation. Keep deploys paused. Verify the rollback revision
still exists, matches the saved digest and accepts the current ledger.

```sh
python3 scripts/cloud_run_deploy.py rollback-plan --service service-warm.json \
  --before revision-warm.json
```

Use the returned `service_flags` on `gcloud run services update` to restore the
recorded service minimum, then `traffic_flags` on `gcloud run services
update-traffic` to restore the known warm revision (and its immutable CPU,
revision minimum and env). If the original warmth was revision-level only,
the old service minimum is zero; do not manufacture a new service minimum.
Verify service scaling and 100% traffic with `service-config --serving
OLD_REVISION`, the revision config and digest with `config` against the
snapshot, and the same health/auth and backlog checks at the stable URL.
Once the loops are draining, pause both external senders, account for
outstanding deliveries and remove rollout tags. Do not reset the database.
Traffic rollback does not reset the deploy template: keep automation paused
until a separately reviewed repair reconciles it with the warm configuration
and the revision and service checks are clean.

Restore a backup only under separate restore authority. Restore in isolation
first, fence old deliveries before reopening ingress to senders, check the
ledger and backlog, and use a new external epoch above the pre-restore
high-water mark. For a service already in external mode, run the guarded
declaration without `--rollout` and with `--epoch-floor HIGH_WATER` to
produce that epoch without changing billing, senders or mode. After
reactivation, force a sweep and prove a full audit
finds stale waits behind the saved cursor and converges without duplicates.
