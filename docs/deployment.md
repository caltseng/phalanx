# Versioned deployment tooling

The deployment CLI provides templates, explicit environment loading and foreground
entrypoints, not scheduling, trust grants or live changes.
Keep revisions and private rollout receipts in the operator's runbook.
See [ownership](architecture.md#deployment-and-recovery-boundaries).

Use [Go package verification](go-server-release.md) and
[local backend setup](configuration.md#local-storage-modes); templates default to SQLite.

## Standing authority for compatible upgrades

Authorized service operators may execute routine compatible reviewed/checks-green upgrades
under standing owner deployment authority. Do not require repeated routine permission or a
particular Captain/session. This does not let item writers use Captain credentials or stop
services they do not own. If authority or exact service ownership is unknown, name the
blocker and responsible operator. Destructive operations, possible data loss, schema
downgrades, new services and credential-scope changes require explicit owner decisions.
Trust/privacy and required review/CI remain hard.

Use the existing supervisor and deployment tooling:

1. Pin the reviewed/checks-green candidate and previous installed revision. Privately inventory
   the exact API database/URL/config and supervisor, authenticated status, Captain/writer
   bindings, attempts, nonces, capacity and reconciler identity. Coordinate any outage with
   the current Captain. Pause admissions only when schema/protocol requires it; preserve
   healthy native sessions and unrelated development.
2. Take a fresh supported `server backup` to a new private destination and validate integrity
   and expected records. Rehearse the **complete** installed-to-pinned schema transition on a
   disposable copy, including every intervening step. Startup is not a general schema
   upgrader: use [existing-store conversion](development.md#existing-store-conversion) when
   applicable. Probe the candidate API against the copy without live credentials, GitHub
   writes or native launches; verify records, versions, allocations and integrity. Record
   revisions and steps. Missing migration knowledge, an invalid backup or unexplained
   differences block rollout; never improvise live SQL.
3. Retain the pinned previous package/config and prove a compatible rollback path. Stop only
   the **exact API service**, through its owning supervisor and identified child if required.
   Preserve URL, database, credentials and board settings. Never select by process name/port,
   start a second API, initialize/reset live state or replace writers. Leave the reconciler
   and native schedules untouched for API-only upgrades. A separately required reconciler
   upgrade uses its own exact owner and sole-instance stop/start.
4. Apply only the rehearsed transition, install the complete pinned revision and restart through
   the same supervisor. Check health and authenticated owner/runner identity, preserved
   bindings/attempts/nonces/capacity, one intended API and the existing reconciler's fresh
   heartbeat. Exercise affected routes and genuine writer continuity/retries without
   fabricating live work. Restore admissions to the recorded owner setting if paused.
5. On failure, stop the candidate through the same owner. Restore the previous package/config
   only if compatible with the resulting schema. Never restore an older database over active
   writers or hide a schema downgrade in rollback. If compatibility is unproven, keep the
   affected API safely stopped, preserve evidence and request an owner recovery decision.
   Do not begin an upgrade without recoverable rollback.

Record source merge, installed package/API revision, schema/rehearsal/backup verification,
continuity and retained-instruction receipts separately. **Source merge is not a deployed
result.** Notify the current Captain after a successful rollout for bounded reconciliation
and eligible-capacity refill; this grants no capacity increase.

Dispatch overdue is a loaded 60-minute API constant; verify adoption through the reviewed
upgrade, never monkeypatch. Backlog/pickup warnings and holds remain 30 minutes.

## Automatic Cloud Run deployment

[`deploy.yml`](../.github/workflows/deploy.yml) deploys each `main` push after the CI
workflow succeeds for that exact commit. Runs are serialized: a running deploy is never
cancelled, a newer queued run replaces an older queued one, and commits already serving or
superseded by a serving descendant are skipped. Each deploy:

1. Authenticates through Workload Identity Federation; GitHub holds no keys or tokens.
2. Requires one revision with all traffic, then reads its commit from the image's
   `--version`. It refuses when that commit is unknown or the candidate's PostgreSQL
   migrations, ledger list or logical schema differ. It never migrates: apply schema
   changes through the upgrade procedure above. Runtime startup also refuses mismatches.
3. Builds the `api` image from that commit, pushes it to Artifact Registry and checks the
   pinned linux/amd64 manifest digest reports that commit.
4. Takes an on-demand Cloud SQL backup and requires `SUCCESSFUL`. These backups persist
   until an operator deletes them.
5. Deploys a revision pinned to the digest with no traffic and a `deploy-candidate` tag,
   and refuses any change other than the image to its settings, secrets, account or scaling.
6. Checks `/health`, a 401 for unauthenticated owner status and, when configured, a
   non-owner Secret Manager credential that must read `/v1/flags` and get 403 for owner status.
7. Moves all traffic to the new revision and repeats the checks; on failure it restores all
   traffic to the previous revision. It always removes the tag. Revisions, even refused
   ones, are retained.

Repository variables configure it: `PHALANX_DEPLOY_WIF_PROVIDER`,
`PHALANX_DEPLOY_SERVICE_ACCOUNT`, `PHALANX_DEPLOY_PROJECT`, `PHALANX_DEPLOY_REGION`,
`PHALANX_DEPLOY_SERVICE`, `PHALANX_DEPLOY_IMAGE` (repository path without tag),
`PHALANX_DEPLOY_SQL_INSTANCE` and optional `PHALANX_DEPLOY_PROBE_SECRET`. Without the first
two the workflow skips. The deploy account needs Cloud Run deploy and traffic rights,
act-as on the runtime account, Artifact Registry write, Cloud SQL backup creation and
access to the probe secret only.

**Pause** by setting `PHALANX_DEPLOY_PAUSED` to `true` or disabling the workflow; later
runs then skip. **Roll back** by pausing, then
`gcloud run services update-traffic <service> --region <region> --to-revisions <previous>=100`
with a revision from `gcloud run revisions list`. Pipeline revisions share their
predecessor's schema; restoring a backup is a destructive owner decision.

For intake's retired default-null field, follow the [receipt contract](../SPEC.md#intake-receipt-fingerprints)
and disposable bidirectional rollback rehearsals; unchanged older packages cannot replay
intermediate null-omitting receipts.

## Google sign-in for Scribe

Scribe can sign the owner in with a Google account instead of a pasted owner token. It is
off unless all five server settings below are present; partial configuration fails startup.
Captain, writer, reconciler and CLI bearer authentication is unchanged, and the owner-token
form stays available as a fallback.

1. In the Google Cloud console for the project, configure the OAuth consent screen
   (internal or external; scopes `openid` and `email` only).
2. Create an OAuth client ID of type **Web application**. Add exactly one authorized redirect
   URI: the public Scribe origin plus `/operator/auth/google/callback`, for example
   `https://phalanx-api-<hash>.<region>.run.app/operator/auth/google/callback`. No JavaScript
   origins are needed.
3. Store the client secret and a new random session secret (at least 32 URL-safe characters,
   for example `python -c "import secrets; print(secrets.token_urlsafe(48))"`) in Secret
   Manager, and grant the Cloud Run runtime account `roles/secretmanager.secretAccessor` on both.
4. Configure the service once, outside the image pipeline (the pipeline refuses
   configuration drift in its own deploys and keeps whatever the service already has):

   ```powershell
   gcloud run services update <service> --region <region> `
     --update-env-vars "PHALANX_GOOGLE_CLIENT_ID=<client-id>,PHALANX_GOOGLE_REDIRECT_URL=https://<host>/operator/auth/google/callback,PHALANX_GOOGLE_ALLOWED_EMAILS=<owner@example.com>" `
     --update-secrets "PHALANX_GOOGLE_CLIENT_SECRET=<client-secret-name>:latest,PHALANX_SESSION_SECRET=<session-secret-name>:latest"
   ```

   Use a `^;^` delimiter prefix if you list several comma-separated allowed emails.
   Local servers set the same variables in the supervisor environment; a loopback
   `http://127.0.0.1:<port>/operator/auth/google/callback` redirect is accepted.
5. Open `/operator/`, choose **Sign in with Google**, and confirm an allowlisted account
   reaches the board and another account is refused.

Sessions are HMAC-signed with `PHALANX_SESSION_SECRET` and carry no data beyond the email
and expiry; they need no database and work across instances. Each request rechecks the
allowlist, so removing an email ends its sessions immediately; rotating the session secret
ends all sessions. Sessions last 12 hours. The ID token comes directly from Google's token
endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of signature checks;
issuer, audience, expiry, nonce and `email_verified` are validated. To disable Google
sign-in, remove all five settings.

## New installation

Install the package and locked dependencies as in [Install Phalanx](install.md), then run:

```powershell
python -m phalanx deploy init
# Or select a new absolute directory and another port:
python -m phalanx deploy init --home D:\.phalanx_muster --port 8765
```

Home precedence: `--home`, `PHALANX_HOME`, then `~/.phalanx_muster` on every OS.
Initialization refuses existing directories, even empty; it never follows the locator
or updates an installation. `--port` sets matching client/server defaults; `--api-url`
overrides client URLs. Require HTTPS or credential-free loopback HTTP; hosted access
needs a TLS proxy.

Generated files contain no credentials, database or live state:

| File | Configure before use |
| --- | --- |
| `deployment.json` | Absolute environment/client/scratch paths and server host/port; set `server.go_binary` to the verified Go package's absolute binary. |
| `private.env.example` | Copy privately to `private.env`; supply owner/runner/GitHub tokens. Restrict to the service account (POSIX mode 600 or a private Windows ACL). The new directory requests POSIX mode 700; Windows permissions need owner verification. |
| `shift.json`, `charter.toml`, `reconciler.json` | Runtime/workspace, repository mappings, goal and stable reconciler ID. See [Captain configuration and charter](direct-path.md#run-a-captain-on-the-direct-path). |

Concurrency uses persisted owner dispatch settings, not the charter. New installations
default to Building 5 and Total 10; configure the pair in Scribe or the dispatch settings API.
Never put credentials in JSON configs. Discovery is optional: use `--home`, `PHALANX_HOME`
or the existing `~/.phalanx/muster.json` locator. See [direct-path configuration](direct-path.md).

```powershell
# Only for a NEW installation, after configuring private.env:
python -m phalanx deploy cli --home D:\.phalanx_muster -- server initialize
# After setting server.go_binary to the reviewed package:
python -m phalanx deploy run --home D:\.phalanx_muster server
# In a second shell, after health/authentication and repository setup:
python -m phalanx deploy run --home D:\.phalanx_muster reconciler --once
python -m phalanx deploy run --home D:\.phalanx_muster reconciler
python -m phalanx deploy cli --home D:\.phalanx_muster -- shift status
```

Never persist initialization. `server initialize` exclusively creates a new canonical
store at absolute `PHALANX_DB` under the service lock, without HTTP. Existing files are
refused; Go refuses missing stores. `--initialize-database` is refused with guidance
to the explicit offline initializer.
Only the Go HTTP server and explicit offline admin open storage. The SQLite Go child
holds the database-adjacent OS lock; with [PostgreSQL](configuration.md#local-storage-modes)
`deploy run server` holds `deployment.json.service.lock`. Reconciler scratch locks are separate.

Configure **one** supervisor per foreground service (Windows service/task, systemd or
launchd): absolute installed interpreter, fixed working directory outside repositories,
service-account environment, restart backoff and private logs. Stop its exact owned tree
before replacement; never stack watchdogs/restart loops. Inventory and retire old
Python launchers with their owner; the current package cannot start them.

Windows `--record-dir`: contiguous generation records; restarts only after a proven-quiescent
predecessor. `--record`: single-invocation evidence, not a locator; occupied retries fail.
[Restart and operator-only recovery](windows-api-supervisor.md#restartable-generation-records).

### Windows critical-service scheduling under host load

Configure the API and reconciler tasks with Normal process priority (Task Scheduler priority 5), not the
default priority 7 (BelowNormal). Verify the actual listener **and** virtual-environment
launcher with `Get-Process -Id <verified-PID>` (`PriorityClass`, `BasePriority`) and inspect
the exact owning task's `Settings.Priority`.

The API and reconciler entrypoints promote only their own inherited Idle/BelowNormal Windows process to
Normal before serving or reconciling and log the correction. They preserve Normal/higher classes, never
choose High/Realtime and fail visibly if Windows rejects the operation. Other platforms,
CLI commands and writers are unchanged. Keep the supervisors correct too;
the services do not edit tasks or other processes.

[Windows API supervision](windows-api-supervisor.md).

Git commands have a 60-second completion limit; timeout/interruption stops only their
owned tree. Windows cleanup and direct-child reap each allow five seconds. Surface start/
timeout/cleanup failures, including ref probes; only documented absent-ref exits mean
absence. Reconciler failures retain last-known observations, log errors and preserve
unrelated passes. Priority, health and Git bounds do not prove host-load latency,
admission or writer continuity; verify affected authenticated operations under comparable load.

## Environment and local shims

`environment_file` accepts literal `KEY=VALUE` syntax or an existing `.json` object of
supported string settings: owner/runner/GitHub tokens, `PHALANX_DB`, `PHALANX_API_URL`,
`PHALANX_HOME`, `PHALANX_SHIFT_CONFIG` and API-only PostgreSQL settings. Server-only settings such as
`PHALANX_LOCAL_BOARD` belong in the owning supervisor's inherited environment.
Unknown/duplicate keys
and empty values fail without printing values. No shell is evaluated. Inherited settings
take precedence; audit them on the service account. `shift_config` supplies
`PHALANX_SHIFT_CONFIG` only when unset.

Git/GitHub credentials and noninteractive credential helpers belong to the service account,
not shell injection. The reconciler uses `PHALANX_GITHUB_TOKEN` for provider reads and
sanitizes inherited `GIT_*` overrides; configure the normal Git credential helper separately.

No wrapper is required. Any retained local shim should only delegate:

```powershell
# Machine-local phx.ps1; paths supplied by the operator:
& $env:PHALANX_PYTHON -P -m phalanx deploy cli --config $env:PHALANX_DEPLOYMENT -- @args
exit $LASTEXITCODE
```

Service tasks call `deploy run --config <absolute deployment.json> server` or `reconciler`
directly. Keep settings, credentials and minimal shims outside Git; reusable behavior belongs
in the pinned package. Use supported runtime discovery/trust tools, not private app SQLite
queries or ad-hoc trust probes. Only the owner grants repository trust.

[Package selection](configuration.md#http-package-selection): CLI package overrides
saved `server.go_binary`. Neither rewrites files or automatically falls back.
Reconciler remains Python and rejects HTTP-only CLI options.

For prepared Windows npm environments, retain dependencies, browsers and `lock.sha256`
externally. Any shim delegates to pinned `scripts/checks.ps1 -EnvironmentRoot $PSScriptRoot`
with `@args`. See [prepared checks environments](direct-path.md#prepared-checks-environments)
for lock normalization, junction behavior and operator-only provisioning. Other platforms
use their repository's prepared checks prefix, not this Windows helper.

## Existing runtime: reviewed adoption, not a rename

Existing homes, explicit `captain.json` and service/worktree/session paths remain valid.
**Never run `deploy init` on a live home, rename it, change its locator or relocate its
database to adopt a spelling.** Existing absolute database paths remain unchanged.

Before upgrading, the service owner completes the Go package rehearsal and explicitly
configures `server.go_binary` or `--go-binary`; no live config/task rewrite occurs.
Retain a verified previous Go package and current-data rollback evidence.

Reference existing paths without copying private values:

```json
{
  "environment_file": "<absolute existing private env.json or private.env>",
  "shift_config": "<absolute existing captain.json or shift.json>",
  "server": {"host": "127.0.0.1", "port": 8000},
  "reconciler_config": "<absolute existing reconciler.json>",
  "reconciler_state": "<absolute existing reconciler scratch directory>"
}
```

`python -m phalanx deploy check --config <that file>` checks paths/credential presence
read-only, not connectivity, schema or GitHub. It starts no services and changes no config
or SQLite. Do not add/change an existing API's `PHALANX_HOME` without owner review of its
identity; explicit configs work without it.

Use the [upgrade procedure](#standing-authority-for-compatible-upgrades). Retire an old
watchdog before its replacement starts. If changing reconciler launchers, stop the exact
previous instance before `--once`, verify its stable identity/fresh heartbeat, then start
one persistent supervisor with the same scratch path. Never run both concurrently.
Use explicit authenticated status when muster-home identity is not configured. Do not
update a writer's environment underneath it, delete runtime data or import retired client
SQLite state.

Adoption preserves the saved dispatch limits and actual writer allocations. Capacity-setting
changes are separate owner actions through [dispatch settings](../SPEC.md#settings-and-dispatch-gates),
not a deployment default or an inference from stage labels.

## Coordination-policy adoption boundary

Source check-in does not install code, convert a schema or refresh retained conversations.
Use the upgrade procedure above before relying on new routes or generated instructions.
Instruction/CLI-only changes do not inherently require a service restart; inspect the actual
diff and preserve unrelated installed changes.

Refresh sessions through supported messaging: relay reviewed canonical sections verbatim,
expand configured commands and record recipient/revision/acknowledgment. Printed templates
are not kickoffs; never reserve another writer for refresh or contact ended writers.
Follow [Captain refresh](direct-path.md#captain-shifts-and-handoff). Private charters/schedules
retain their owners; preserve authority, output ceilings and repository protections.

Keep package/schema verification, external configuration and retained-instruction receipts
separate. Adoption remains partial until the applicable receipts are verified; a sent message
is not readback, and deferred control-plane evidence still requires authenticated reconciliation.
