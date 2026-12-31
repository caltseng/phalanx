# Deployment

[Eligible `main` pushes automatically deploy to Cloud Run with Cloud SQL PostgreSQL](cloud-run-trigger.md).
The CLI supports local self-hosting with templates, explicit environment loading and
foreground entrypoints, not scheduling, trust grants or live changes. Record revisions and
receipts in the runbook. See
[ownership](architecture.md#deployment-and-recovery-boundaries).

## Automatic Cloud Run deployment

[`deploy.yml`](../.github/workflows/deploy.yml) deploys eligible `main` pushes after CI
succeeds for that exact commit. Runs are serialized: a running deploy is never cancelled,
the latest arrival replaces a pending deploy, and a candidate already serving or
superseded by a serving descendant is skipped. Each deploy:

1. Authenticates through Workload Identity Federation; GitHub holds no keys or tokens.
2. Requires one all-traffic revision and reads its commit from the image's `--version`.
   It requires a known serving commit and complete
   [migration manifests](../server/internal/postgres/README.md#migrations). Only unchanged
   or rollback-safe additive schemas qualify; apply migrations through the
   [upgrade procedure](#standing-authority-for-compatible-upgrades). Startup refuses mismatches.
3. Builds the `api` image from that commit, pushes it to Artifact Registry and checks the
   pinned linux/amd64 manifest digest reports that commit.
4. Takes an on-demand Cloud SQL backup and requires `SUCCESSFUL`. These backups persist
   until an operator deletes them.
5. Deploys a no-traffic revision pinned to the digest with a `deploy-candidate` tag,
   applies only [declared Google sign-in](google-sign-in.md#deploy-pipeline-settings) settings,
   advances any active [external-maintenance](cloud-run-maintenance-rollout.md) audit epoch
   and rejects other revision-setting, secret, account or service-scaling changes.
6. Checks `/health`, a 401 for unauthenticated owner status and, when configured, a
   non-owner Secret Manager credential that must read `/v1/flags` and get 403 for owner status.
7. Moves all traffic to the new revision and repeats the checks; on failure it restores all
   traffic to the previous revision. It always removes the tag. Revisions, even refused
   ones, are retained.

For `PORT` failures, check startup logs. Schema incompatibility requires the
[additive migration procedure](../server/internal/postgres/README.md#additive-migrations),
not port changes. Paired SQLite bumps must match a reviewed additive upgrade;
never run it against PostgreSQL.

Repository variables configure it: `PHALANX_DEPLOY_WIF_PROVIDER`,
`PHALANX_DEPLOY_SERVICE_ACCOUNT`, `PHALANX_DEPLOY_PROJECT`, `PHALANX_DEPLOY_REGION`,
`PHALANX_DEPLOY_SERVICE`, `PHALANX_DEPLOY_IMAGE` (repository path without tag),
`PHALANX_DEPLOY_SQL_INSTANCE` and optional `PHALANX_DEPLOY_PROBE_SECRET`. Without the first
two the workflow skips. The Google Cloud-specific pipeline needs an existing service, which
[first-time bootstrap](cloud-run-bootstrap.md) creates with its database, least-privilege
accounts and Workload Identity Federation.

**Pause** by setting `PHALANX_DEPLOY_PAUSED` to `true` or disabling the workflow; later
runs then skip. **Roll back** by pausing, then
`gcloud run services update-traffic <service> --region <region> --to-revisions <previous>=100`
with a revision from `gcloud run revisions list` whose build accepts the current ledger;
restoring a backup is a destructive owner decision. See
[custom domain](cloud-run-bootstrap.md#custom-domain).

## Standing authority for compatible upgrades

Standing owner authority lets service operators apply routine compatible reviewed/checks-green
upgrades without repeat permission or a particular Captain/session. Writers may not use
Captain credentials or stop services they don't own. If authority, ownership or access is
unknown, name the blocker and responsible operator. Destructive operations, possible data loss, schema
downgrades, new services and credential-scope changes require explicit owner decisions.
Trust/privacy and required review/CI remain hard.

Use supported operator tooling and configured role credentials for production queue operations,
diagnosis and recovery, not direct SQL or interactive automation logins.

The pipeline above performs routine production upgrades. Schema changes and local
self-hosted upgrades go through the existing service owner:

1. Pin the reviewed/checks-green candidate and previous revision. Privately inventory the
   exact API database/URL/config and service owner, authenticated status, Captain/writer
   bindings, attempts, capacity and reconciler identity. Coordinate any outage with the
   current Captain; pause admissions only when schema/protocol requires it.
2. Take a fresh supported backup (on-demand Cloud SQL, or locally `phalanx-server backup` or
   `phalanx-postgres backup`) and validate it. Rehearse the **complete** installed-to-pinned
   schema transition on a disposable copy, including every intervening step. Startup is not a
   general schema upgrader: a schema change needs its own reviewed offline conversion.
   Probe the candidate against the copy without live credentials, GitHub
   writes or native launches. Missing migration knowledge, an invalid backup or unexplained
   differences block rollout; never improvise live SQL.
3. Retain the previous package/revision and prove a compatible rollback path, such as a
   [tolerant build](../server/internal/postgres/README.md#additive-migrations). Change only the
   **exact API service** through its owner, preserving URL, database, credentials and board
   settings. Never select by process name/port, start a second API, initialize/reset live
   state or replace writers. Leave the reconciler and native schedules untouched.
4. Apply only the rehearsed transition, then check health, authenticated identity, preserved
   bindings/attempts/capacity, one intended API and the reconciler's fresh heartbeat.
   Restore admissions to the recorded owner setting if paused.
5. On failure, return to the previous package/revision only if it is compatible with the
   resulting **current** data. Never restore an older backup over accepted writes or hide a
   schema downgrade in rollback. If compatibility is unproven, keep the affected API safely
   stopped, preserve evidence and request an owner recovery decision.

**Source merge is not a deployed result**, and deployment does not refresh retained
conversations. Record installed revision, schema/backup verification and retained-instruction
receipts separately. Refresh sessions through supported messaging under
[Captain refresh](direct-path.md#captain-shifts-and-handoff): relay reviewed canonical
sections verbatim and record recipient/revision/acknowledgment; a sent message is not
readback. Notify the current Captain after a rollout for bounded reconciliation; this
grants no capacity increase.

## Client adoption

Switch the `phx` wrapper and snapshot-bound shift commands together. Hold `phx shift launch`,
back up and replace all, then run `phx shift client-check --config <config>` to verify
kickoffs use this client. That check does not verify the reconciler.

For a local reconciler adoption, record the UTC cutover time, stop the exact old
supervisor and reconciler process tree, confirm it exited, and start the updated supervisor
with the same config and state directory. Changing a task action only affects
future launches; an orphan can keep the state lock while the scheduler shows
`Ready`. Never remove the lock file to force a takeover.

From the adopted snapshot, run
`phx reconcile --status --state <state-dir> --since <cutover-time-with-timezone>`.
On Windows, add `--windows-task "<task name>"` to also inspect the last Task
Scheduler result. The command exits nonzero for a missing or stale heartbeat,
a different client snapshot, no clean pass by the replacement, a failed pass,
or a failed scheduled launch. An ignored overlapping trigger is not a failed
launch; the live receipt still has to pass all checks. For a long-running
schedule, use the same command without `--since` as a routine Captain health
check. A one-shot run cannot satisfy the live-service check. Restore backups
on a failed adoption and verify the restored service the same way.

The supervisor must append both stdout and stderr to private logs and preserve
the reconciler's exit code. Task Scheduler's result doesn't include stderr;
exit 1 alone does not distinguish a state-lock refusal from a config or
startup failure.

Completed observations and check results can be replayed against server fences;
an interrupted check does not publish a partial result. The OS releases the
state lock when the owning process exits, including after forced termination.
If only the reconciler was forcibly terminated, confirm its check descendants
have exited before restarting; release of the state lock does not prove that
no child is still using the scratch worktree.

Use the Captain's [pickup checkpoint](../phalanx/prompts/captain.md#pickup-between-long-steps)
before taking the launch hold and after verifying the new or restored client and releasing
the hold. Do not launch between those points.

## Local self-host (unsupported for production)

Templates default to [SQLite](configuration.md#local-storage-modes); run a verified
[Go package](../server/README.md#build-a-package).

### New installation

1. [Install the package](install.md#install-the-package), then run `python -m phalanx deploy init`
   in either shell, before creating the home or database. Optional: `--port`.
   Home precedence: absolute `--home`, `PHALANX_HOME`, then `~/.phalanx_muster`.
   It refuses even empty directories. [Resume existing homes](resume.md), never empty them.
2. Follow the [configuration checklist](self-host.md) for generated files and service-account
   credentials. Use the verified package's absolute `server.go_binary` path; never put secrets
   in JSON. Require HTTPS or credential-free loopback HTTP.
3. **SQLite:** Export the absolute `PHALANX_DB` from `private.env` into the shell and run the
   verified binary with `initialize`: `& "D:\packages\reviewed\phalanx-server.exe" initialize`
   (PowerShell) or `/opt/phalanx/reviewed/phalanx-server initialize` (POSIX).
   **PostgreSQL:** Follow [storage settings](configuration.md#local-storage-modes) and
   [native initialization](../server/internal/postgres/README.md#explicit-native-command) instead.
4. After successful initialization, run `python -m phalanx deploy run --home <absolute-home> server`.
   After health, authentication and repository setup, run the same command with `reconciler`
   in a second shell. Use the home created in step 1.

Configure **one** supervisor per service: absolute interpreter, working directory outside
repositories, service-account environment, restart backoff and private logs. Use Normal
priority on Windows.

[Repository mappings](configuration.md#reconciler-config) reload per pass without a restart.
Invalid edits keep the last valid map and report repair guidance.

### Existing installations

**Never run `deploy init` on a live home, rename it, change its locator or relocate its
database.** `deploy check --config <file>` read-only checks paths, credential presence and,
through `server.go_binary`, storage settings, without opening the store, locking or starting
a server.
Upgrade and roll back through the [upgrade procedure](#standing-authority-for-compatible-upgrades):
select the verified package with [package selection](configuration.md#http-package-selection);
rollback selects the verified previous package on compatible current data. Retire an old
watchdog or reconciler launcher before its replacement starts; never run two concurrently.
Upgrades preserve saved dispatch limits and writer allocations; capacity changes are owner
actions through [dispatch settings](../SPEC.md#settings-and-dispatch-gates).
