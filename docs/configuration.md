# Configuration

The server reads environment settings. Direct clients support explicit config paths or the
[muster locator](#direct-muster-discovery-and-status). Record paths and credentials
privately; never initialize a second store to repair discovery.

[`deploy init`](deployment.md) creates new-install templates under `~/.phalanx_muster`;
`deploy run` and `deploy cli` use a local `deployment.json` for private environment,
shift/reconciler paths and loopback host/port. Explicit existing locations stay valid.
This setup never renames or upgrades live directories.

## HTTP package selection

The HTTP server is the packaged Go executable. Set an absolute
`server.go_binary` in `deployment.json` or pass `--go-binary`; it must name the
verified extracted package's binary, beside its `assets` directory. Missing
packages fail explicitly; there is no fallback or PATH search. `--go-binary`
overrides the saved path without rewriting configuration.
This option applies only to `server`; the reconciler remains Python.

Server config accepts only `host`, `port` and optional `go_binary`.
The service owner follows the [release procedure](go-server-release.md)
for explicit package selection, upgrades and current-data rollback; upgrading
does not edit its command/task.

## Direct muster discovery and status

For an existing direct muster, discovery uses `--home <absolute directory>` first, then
`PHALANX_HOME`, then exactly one locator: `~/.phalanx/muster.json` (`~` is the current
user's home on Windows, macOS and Linux). Create that locator yourself, containing only:

```json
{"home": "/absolute/path/to/existing/muster"}
```

On Windows use a JSON path such as `"C:\\muster"`. Arrays, extra fields, duplicate `home`
fields, relative paths and missing directories fail; Phalanx never scans for another
muster or falls back after an invalid override. Discovery never initializes, migrates,
moves or deletes state. Existing explicit config commands work without a locator.

The selected directory contains `shift.json`, `charter.toml`, `reconciler.json` and
`private.env`. The shift config can omit `charter` or use `charter.toml` (an absolute
path to that same file also works). Other config paths, such as checkout and worktree
mappings, should be absolute.

### Private environment file

`private.env` holds literal `KEY=VALUE` lines for `PHALANX_RUNNER_TOKEN`,
`PHALANX_GITHUB_TOKEN`, optionally `PHALANX_OWNER_TOKEN`, `PHALANX_DB`,
`PHALANX_API_URL`, `PHALANX_HOME` and `PHALANX_SHIFT_CONFIG`, plus server/admin-only
PostgreSQL settings (`PHALANX_STORAGE`, `PHALANX_POSTGRES_DSN`,
`PHALANX_PG_MAX_CONNECTIONS`, `PHALANX_PG_BIN`) that direct clients do not export
and `deploy cli`/reconciler children do not receive (except non-secret `PHALANX_STORAGE`).
Blank lines and whole-line `#` comments are allowed; matching outer single/double
quotes are removed, without escapes, interpolation, inline comments or shell execution.
Duplicate/unknown keys and empty values fail. Protect this file with your OS's private-file
permissions; never commit it. Existing environment values take precedence.
Tokens are loaded only into the environment and never included in status output.
Server-only `PHALANX_LOCAL_BOARD` belongs in the owning supervisor's environment,
not the client private environment file. Remove any old entry from that file when
upgrading; enabling the board still requires the explicit Go server opt-in below.

### Status and explicit configuration

```text
python -m phalanx muster status
python -m phalanx muster status --home <absolute directory>
python -m phalanx shift status
python -m phalanx reconcile
```

Without explicit configs, `shift` derives `shift.json` and the charter, and `reconcile`
derives `reconciler.json` and its scratch directory `<muster>/reconciler` (overridable
with `--state`). Both accept `--home`; `shift` accepts it before or after its action.
Explicit `--config` and `PHALANX_SHIFT_CONFIG` retain their existing behavior without
loading `private.env`; an explicit `--home` instead selects the muster layout.
Explicit reconciler configs still need `--state`. `shift prompt` remains usable without
any configuration.

Start the intended API yourself with `PHALANX_HOME` set to this directory, alongside its
**existing** database path and credentials. Authenticated `GET /v1/muster/status` reports
the API's configured home identity, live Captains, registered open writers, each reconciler's
last heartbeat/age/staleness (15 minutes), and dispatch pause. `muster status` reads this API,
prints JSON, and fails nonzero if it is unavailable or its home identity differs. An empty
reconciler list means none has recorded a heartbeat. Writer presence reports registration
state; inspect native sessions separately to verify process liveness. Its `registries`
field, also printed by `onboard`, reports this host's HTTPS reachability of the npm, PyPI
and Go module registries; it never gates work. See the [registry fallback](registry-fallback.md).

Use the [deployment entrypoints](deployment.md#new-installation) to start services explicitly
and runtime schedules to wake Captain/keeper sessions. Existing installs can keep explicit
config paths and live state locations when adopting the locator. For one item's correlated
timeline, see the [paginated API example](api.md#read-one-items-correlated-timeline).

## Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `PHALANX_STORAGE` | Go server and offline admin | Choose default `sqlite` or explicit local `postgres`; invalid selection fails closed. Startup neither creates nor converts stores. |
| `PHALANX_POSTGRES_DSN` | Go server and native PostgreSQL admin | PostgreSQL only: explicit user/database/host/TLS URL, configured privately, never printed. PostgreSQL runtime refuses a nonempty `PHALANX_DB`; SQLite refuses PostgreSQL settings. See [the native reference](../server/internal/postgres/README.md). |
| `PHALANX_PG_MAX_CONNECTIONS` | Go server | PostgreSQL only: positive integer, default 8 physical connections total per process including health/background jobs, four-second acquisition and two-second lock waits. |
| `PHALANX_LISTEN_MODE`, `PORT` | Go server | Default `local` needs explicit loopback host/port. Opt-in `container` needs PostgreSQL, rejects host/port flags and local-board authority, and binds `0.0.0.0` on `PORT` (default 8080). |
| `PHALANX_PG_BIN` | `phalanx-postgres` | PostgreSQL 17 tools directory for native backup/restore; never client database access. |
| `PHALANX_DB` | Server, `server initialize`/`backup`/`restore` | Explicit absolute SQLite path for supported launch/setup. Go refuses missing files, unsupported application/schema identity and non-DELETE journals; no startup migrations. New-store-only `server initialize` creates canonical schema26 offline and refuses existing files. Retained Python raw/admin path defaults are not the supported launch configuration. |
| `PHALANX_HOME` | Direct discovery; API identity | Existing absolute muster directory, overridden by `--home` for clients. The API reports its configured home in `/v1/muster/status`; that identity must match the client's selected home. It does not choose `PHALANX_DB` or start any process. |
| `PHALANX_SHIFT_CONFIG` | `shift` | Explicit shift JSON path when `--config` is absent. Explicit config preserves existing layouts and does not load the discovered `private.env`; an explicit `--home` selects the muster layout instead. |
| `PHALANX_OWNER_TOKEN` | Server, owner CLI commands | Owner bearer token. |
| `PHALANX_RUNNER_TOKEN` | Server, Captain/reconciler commands | Trusted service bearer token; never given to writers. |
| `PHALANX_LOCAL_BOARD` | Server | Set to `1` only on a directly accessed, loopback-bound server to allow tokenless board reads and same-origin `/operator/api/` actions. Local Host and actual loopback peer are required; forwarding headers are rejected. All `/v1` writes retain bearer authorization. Leave unset on hosted servers, reverse proxies and tunnels. See [Work items](work-items.md#operator-work-board). |
| `PHALANX_GOOGLE_CLIENT_ID`, `PHALANX_GOOGLE_CLIENT_SECRET`, `PHALANX_GOOGLE_REDIRECT_URL`, `PHALANX_GOOGLE_ALLOWED_EMAILS`, `PHALANX_SESSION_SECRET` | Server | Optional Scribe Google sign-in; set all five or none. The redirect URL is the server's https (or loopback http) `/operator/auth/google/callback`; its origin is also accepted as same-origin for browser writes behind a TLS-terminating proxy, without trusting forwarding headers; allowed emails are comma-separated verified Google accounts that act as the owner in the browser, each optionally pinned to its Google subject as `email=subject`; the session secret is at least 32 URL-safe characters, distinct from the bearer tokens. Bearer API authentication is unchanged. See [Google sign-in for Scribe](google-sign-in.md). |
| `PHALANX_GOOGLE_VIEWER_EMAILS` | Server | Optional comma-separated verified Google accounts (each optionally `email=subject`) that get read-only board access in Scribe; requires the five Google settings and must not repeat an owner email. See [read-only viewers](google-sign-in.md#read-only-viewers). |
| `PHALANX_API_URL` | Owner CLI commands | API base URL; defaults to `http://127.0.0.1:8000`. `--api-url` before the command overrides it. |
| `PHALANX_GITHUB_TOKEN` | Reconciler, `onboard`, `ingest-issue` | Local GitHub reads, onboarding CI discovery and issue import. Direct writers publish using their configured Git/GitHub credentials. |
| `FORWARDED_ALLOW_IPS` | HTTP server | Trusted proxy peer IPs/networks; unset trusts only `127.0.0.1`, explicit empty trusts none, explicit `*` trusts all peers. Trusted forwarded scheme affects bearer same-origin checks and redirects, never tokenless local-board authority. Configure privately in the supervisor environment; this setting is not accepted by `private.env`'s current allowlist. |

### Local storage modes

Run exactly one API per SQLite file, preserving its OS service lock and existing
supervisor. Explicit PostgreSQL 17 supports multiple API processes against a
dedicated compatible database, without a filesystem ownership lock. Its single
Go state machine still serializes mutations through database advisory locks.
Record the selected database and backend privately; never print connection URLs.
The [integrated pilot](pilots/postgresql-local.md) records the tested boundaries.

For a new isolated PostgreSQL installation, prefer the
[Compose workflow](../server/containers/README.md), including separate admin and
restricted runtime roles. Native foreground operation uses
`PHALANX_STORAGE=postgres`, a private explicit `PHALANX_POSTGRES_DSN`, no
`PHALANX_DB`, and the ordinary loopback host/port/assets arguments. Initialize
only a new empty target with the [native admin](#postgresql-native-admin)
`phalanx-postgres initialize` before starting HTTP. Import and restore
targets must not be initialized first; see [recovery](recovery.md#local-postgresql-offline-recovery).

A deployment-managed API selects PostgreSQL with `PHALANX_STORAGE=postgres` and a
private `PHALANX_POSTGRES_DSN` (optionally `PHALANX_PG_MAX_CONNECTIONS`) in
`private.env` or the supervisor environment, with `PHALANX_DB` unset; only `local`
listen mode is supported. `deploy run server` and the
[Windows supervisor](windows-api-supervisor.md) then hold
`deployment.json.service.lock`, so one deployment runs one API; conflicting or
incomplete selections fail before launch without printing the DSN. Initialize or
import offline with the verified native admin first; `--initialize-database` stays
SQLite-only. Selecting PostgreSQL never migrates an existing SQLite installation.

To adopt this on an existing deployment, install one reviewed revision for the API
package, `deploy`/supervisor tooling, clients and the verified native admin, and
confirm each reports it before switching. Remove obsolete `--engine` arguments and
saved `server.engine` keys from task actions and `deployment.json`; the current
tooling rejects them and does not launch. Nothing rewrites installed configuration.

Server/admin PostgreSQL settings do not belong in client configuration:
`deploy run` gives the DSN only to the API, never the reconciler, and direct clients
never export these settings. Clients retain only HTTP URLs and their existing role/scoped
bearer credentials.
Budget overlap explicitly: two runtime pools of eight plus two admin connections
and six reserved slots require 24 database connections. Do not treat an eight-slot
per-process limit as a whole-installation cap.
Container mode drains accepted operations for at most eight seconds, cancels
remaining service-owned work and exits inside ten seconds; expiry is a visible
failure requiring receipt reconciliation. Default local mode keeps its
unbounded graceful drain. See [process lifecycle](../server/containers/README.md#container-lifecycle-and-evidence).

The server defaults to loopback HTTP; arrange HTTPS before exposing it beyond
loopback. Rotate tokens by replacing the environment values and restarting the server.

#### PostgreSQL native admin

Python `server initialize|backup|restore` is SQLite-only and refuses any other
`PHALANX_STORAGE`. Administer PostgreSQL by running the native
`phalanx-postgres initialize|migrate|version|import-sqlite SOURCE|backup DESTINATION|restore SOURCE`
directly. It requires `PHALANX_POSTGRES_DSN`, rejects `PHALANX_DB` and never starts
HTTP; `--build-info` prints its credential-free pinned commit and schema. Build it
from a clean reviewed revision:

```powershell
$head = git rev-parse HEAD
go -C server build -trimpath -buildvcs=false -ldflags "-X main.revision=$head" -o C:\private\phalanx-postgres.exe ./cmd/phalanx-postgres
if ($LASTEXITCODE -ne 0) { throw "Admin build failed" }
C:\private\phalanx-postgres.exe --build-info
```

## Reconciler config

The reconciler reads `reconciler.json` from muster discovery or an explicit `--config`:

```json
{
  "base_url": "http://127.0.0.1:8000",
  "reconciler_id": "desktop",
  "validation_policy": "C:/muster/validation.json",
  "repositories": {
    "registered-repo-id": {
      "checkout": "C:/enlistments/example",
      "base_branch": "main"
    }
  }
}
```

| Key | Meaning |
| --- | --- |
| `base_url` | API base URL. |
| `reconciler_id` | Stable reconciler identity across restarts; scopes its heartbeat and flags. |
| `repositories` | Registered repository ID to `checkout` and `base_branch`. An optional `post_merge_check` names the repository's [post-merge deployment check](direct-path.md#post-merge-deployment-status). |
| `validation_policy` | Absolute path, outside every checkout, of the [validation policy](validation-policy.md). The reconciler runs local checks and observes required GitHub checks from this policy. Local failures are flags, not a gate. |
| `notify_command` | Executable and arguments, such as `["python", "notify.py"]`, receiving each reconciler owner-notify flag once as JSON on stdin. It runs without Phalanx token variables and has 30 seconds. Failures are printed as actionable errors. |

Keep the reconciler scratch directory outside mapped checkouts and private to its account.
The [shift config and charter](direct-path.md#run-a-captain-on-the-direct-path) define native
session launching. Exactly two persisted dispatch settings control writers:
`max_building_writers` (Building, initially 5) and `max_writers` (Total, initially 10 for a
new store); there is no delivery, per-runner, per-stage or per-charter quota. Change either with
Scribe's **Writer concurrency** control (no token prompt on a trusted local-only board),
or owner-authenticated
`PUT /v1/dispatch/settings` with `{"max_building_writers": 5, "max_writers": 10}`.
The pair updates atomically; omitted settings remain unchanged. Both must be strict integers
1..2147483647, with Building <= Total. Lowering below usage preserves all existing writers
and blocks affected admissions; raising takes effect on the next admission/acquisition retry.
`GET /v1/dispatch/settings` shows both limits, `building_writers`, `delivering_writers` and
`active_writers` (Total usage), all derived from registered allocations.
Charter shift settings and rejected legacy keys are documented with
[Captain shifts and handoff](direct-path.md#captain-shifts-and-handoff). Charter concurrency
keys are rejected in favor of dispatch settings. Existing-store limits and conservative
allocations require [reviewed adoption](deployment.md#existing-runtime-reviewed-adoption-not-a-rename),
not a client-driven increase. The reconciler runs local checks serially and never configures
publication or merging.

Writer credentials live only in the item's Git directory. Captains wake through their runtime
scheduler, not a CLI process.

The shift repository mapping may additionally specify `checks_environment`, the exact prepared
interpreter or command prefix included in writer kickoffs. It is not a runner validation-policy
command and need not be Python. The [prepared checks environment guide](direct-path.md#prepared-checks-environments)
documents the tracked npm wrapper, lockfile-staleness check and worktree `node_modules`
junction. Only the operator provisions dependencies; writers never install them.
