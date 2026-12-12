# Deployment

Production runs on Cloud Run with Cloud SQL PostgreSQL; eligible `main` pushes deploy automatically.
The deployment CLI covers local self-hosting: templates, explicit environment loading and
foreground entrypoints, not scheduling, trust grants or live changes. Keep revisions and
private rollout receipts in the operator's runbook.
See [ownership](architecture.md#deployment-and-recovery-boundaries).

## Automatic Cloud Run deployment

[`deploy.yml`](../.github/workflows/deploy.yml) considers a `main` push only after CI
succeeds for that exact commit. CI runs the usual tests on every `main` push, including
docs-only pushes, and a newer push cannot cancel a pending run for an older push.
Deploy compares the full push (`before` to `after`), not the head's
first parent or the serving revision. It matches Docker build/context inputs (including
vendored dependencies, embedded Markdown/SQL and shipped assets), Git attributes,
Actions workflows and local actions, and the deploy scripts. When none changed, it
skips before Google authentication, deployment concurrency, image build, backup or
any Cloud Run operation. The Python client prompts under `phalanx/prompts/` are not
inputs to the Cloud Run image; a push limited to `docs/deployment.md` and
`phalanx/prompts/worker.md` (such as policy PR #526) does not roll out after the filter
is on `main`, provided that push has no other deployment inputs. The filter installation
itself is eligible because it changes workflow and deployment inputs; it follows
the same rollout safeguards as any other eligible push.

If the triggering successful CI attempt lacks exactly one readable, matching push
range or Git cannot establish a forward comparison, the release fails before cloud
access. Rerun **all jobs** of CI for the original push to recreate missing/expired
evidence; rerun Deploy for a transient comparison or rollout failure when the
original evidence is intact. If the original CI definition or Git history cannot
produce a valid range, review a new push containing genuine Cloud Run inputs or
use an authorized operator recovery. A later docs-only push never retries an
undelivered runtime change.

Eligible deployments are serialized: a running deploy is never
cancelled, a newer queued run replaces an older queued one, and commits already serving or
superseded by a serving descendant are skipped. If an out-of-order completion displaces
an eligible run with a newer commit, rerun its canceled Deploy workflow using the same CI
evidence; check the candidate SHA, not the order in which jobs queued. Each deploy:

1. Authenticates through Workload Identity Federation; GitHub holds no keys or tokens.
2. Requires one revision with all traffic, then reads its commit from the image's
   `--version`. It refuses when that commit is unknown, either migration ledger
   cannot be read completely, or the candidate's PostgreSQL
   migrations, ledger list or logical schema differ, unless it only appends
   [additive migrations](../server/internal/postgres/README.md#additive-migrations) that the
   serving commit tolerates. It never migrates: apply schema
   changes through the [upgrade procedure](#standing-authority-for-compatible-upgrades).
   Runtime startup also refuses mismatches.
3. Builds the `api` image from that commit, pushes it to Artifact Registry and checks the
   pinned linux/amd64 manifest digest reports that commit.
4. Takes an on-demand Cloud SQL backup and requires `SUCCESSFUL`. These backups persist
   until an operator deletes them.
5. Deploys a revision pinned to the digest with no traffic and a `deploy-candidate` tag,
   applies only [declared Google sign-in](google-sign-in.md#deploy-pipeline-settings) settings
   and refuses any other change to its settings, secrets, account or scaling.
6. Checks `/health`, a 401 for unauthenticated owner status and, when configured, a
   non-owner Secret Manager credential that must read `/v1/flags` and get 403 for owner status.
7. Moves all traffic to the new revision and repeats the checks; on failure it restores all
   traffic to the previous revision. It always removes the tag. Revisions, even refused
   ones, are retained.

Repository variables configure it: `PHALANX_DEPLOY_WIF_PROVIDER`,
`PHALANX_DEPLOY_SERVICE_ACCOUNT`, `PHALANX_DEPLOY_PROJECT`, `PHALANX_DEPLOY_REGION`,
`PHALANX_DEPLOY_SERVICE`, `PHALANX_DEPLOY_IMAGE` (repository path without tag),
`PHALANX_DEPLOY_SQL_INSTANCE` and optional `PHALANX_DEPLOY_PROBE_SECRET`. Without the first
two the workflow skips. The pipeline is Google Cloud-specific and needs an existing service:
[first-time bootstrap](cloud-run-bootstrap.md) creates it, the database, least-privilege
accounts and Workload Identity Federation.

**Pause** by setting `PHALANX_DEPLOY_PAUSED` to `true` or disabling the workflow; later
runs then skip. **Roll back** by pausing, then
`gcloud run services update-traffic <service> --region <region> --to-revisions <previous>=100`
with a revision from `gcloud run revisions list` whose build accepts the current ledger;
restoring a backup is a destructive owner decision. See
[custom domain](cloud-run-bootstrap.md#custom-domain).

## Standing authority for compatible upgrades

Authorized service operators may execute routine compatible reviewed/checks-green upgrades
under standing owner deployment authority. Do not require repeated routine permission or a
particular Captain/session. This does not let item writers use Captain credentials or stop
services they do not own. If authority or exact service ownership is unknown, name the
blocker and responsible operator. Destructive operations, possible data loss, schema
downgrades, new services and credential-scope changes require explicit owner decisions.
Trust/privacy and required review/CI remain hard.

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

## Local self-host (unsupported for production)

Templates default to [SQLite](configuration.md#local-storage-modes); run a verified
[Go package](../server/README.md#build-a-package). `python -m phalanx deploy --help` lists
every subcommand and option.

### New installation

After [installing Phalanx](install.md), run `python -m phalanx deploy init`, optionally with
an absolute `--home` and `--port`. Home precedence: `--home`, `PHALANX_HOME`, then
`~/.phalanx_muster`. Initialization refuses existing directories, even empty, and never
updates an installation. Require HTTPS or credential-free loopback HTTP; hosted access
needs a TLS proxy.

| File | Configure before use |
| --- | --- |
| `deployment.json` | Absolute environment/client/scratch paths, server host/port and `server.go_binary` (the verified package's absolute binary). |
| `private.env.example` | Copy privately to `private.env` and supply owner/runner/GitHub tokens; restrict it to the service account. |
| `shift.json`, `charter.toml`, `reconciler.json` | See [Captain configuration and charter](direct-path.md#run-a-captain-on-the-direct-path). |

Never put credentials in JSON configs. Git/GitHub credentials and noninteractive credential
helpers belong to the service account, not shell injection.

```text
# Only for a NEW installation, with private.env's absolute PHALANX_DB in the environment:
D:\packages\reviewed\phalanx-server.exe initialize
python -m phalanx deploy run --home D:\.phalanx_muster server
# Second shell, after health/authentication and repository setup:
python -m phalanx deploy run --home D:\.phalanx_muster reconciler
```

`phalanx-server initialize` only creates a new store and refuses existing files; never use it for
recovery. Configure **one** supervisor per foreground service (Windows task, systemd or
launchd) with an absolute interpreter, a working directory outside repositories, the
service-account environment, restart backoff and private logs. Never stack watchdogs or
restart loops. On Windows run the API and reconciler tasks at Normal priority.

### Existing installations

**Never run `deploy init` on a live home, rename it, change its locator or relocate its
database.** `deploy check --config <file>` checks paths and credential presence read-only.
It uses the configured `server.go_binary` to validate storage settings without opening the
store, acquiring a lock, or starting a server.
Upgrade and roll back through the [upgrade procedure](#standing-authority-for-compatible-upgrades):
select the verified package with [package selection](configuration.md#http-package-selection);
rollback selects the verified previous package on compatible current data. Retire an old
watchdog or reconciler launcher before its replacement starts; never run two concurrently.
Upgrades preserve saved dispatch limits and writer allocations; capacity changes are owner
actions through [dispatch settings](../SPEC.md#settings-and-dispatch-gates).
