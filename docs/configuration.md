# Configuration

The server reads environment settings. Direct clients support explicit config paths or the
[muster locator](#direct-muster-discovery-and-status). Record paths and credentials
privately; never initialize a second store to repair discovery.

[`deploy init`](deployment.md) creates new-install templates under `~/.phalanx_muster`;
`deploy run` and `deploy cli` use a local `deployment.json` for private environment,
shift/reconciler paths and loopback host/port. Explicit existing locations stay valid.
This setup never renames or upgrades live directories.

## HTTP package selection

The HTTP server is the packaged Go executable named by an absolute `server.go_binary` in
`deployment.json` (beside its `assets` directory). `--go-binary` overrides it without
rewriting configuration. Missing packages fail; there is no fallback or PATH search. The
reconciler remains Python. Upgrades and rollback follow the [upgrade procedure](deployment.md#standing-authority-for-compatible-upgrades).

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

`private.env` holds literal `KEY=VALUE` lines (deployment's `environment_file` may instead
be a `.json` object of the same string settings) for `PHALANX_OWNER_TOKEN`,
`PHALANX_RUNNER_TOKEN`, `PHALANX_GITHUB_TOKEN`, `PHALANX_DB`, `PHALANX_API_URL`,
`PHALANX_HOME` and `PHALANX_SHIFT_CONFIG`, plus server/admin-only `PHALANX_STORAGE`,
`PHALANX_POSTGRES_DSN`, `PHALANX_PG_MAX_CONNECTIONS` and `PHALANX_PG_BIN`. Direct clients
never export the server/admin-only keys, and `deploy cli`/reconciler children receive only
non-secret `PHALANX_STORAGE`. No shell syntax is evaluated; unknown or duplicate keys and
empty values fail, and existing environment values take precedence. Restrict the file to
the service account (POSIX mode 600 or a private Windows ACL) and never commit it. Other
server settings, such as `PHALANX_LOCAL_BOARD` and `FORWARDED_ALLOW_IPS`, belong in the
owning supervisor's environment.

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
**existing** database path and credentials. `muster status` prints the API's
`GET /v1/muster/status` JSON and fails nonzero if the API is unavailable or reports a
different home. Writer presence is registration state, not native-session liveness. For
the `registries` field, see the [registry fallback](registry-fallback.md).

Use the [deployment entrypoints](deployment.md#new-installation) to start services explicitly
and runtime schedules to wake Captain/keeper sessions. Existing installs can keep explicit
config paths and live state locations when adopting the locator. For one item's correlated
timeline, see [operator board data](api.md#operator-board-data).

## Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `PHALANX_STORAGE` | Go server and offline admin | Choose default `sqlite` or explicit local `postgres`; invalid selection fails closed. Startup neither creates nor converts stores. |
| `PHALANX_POSTGRES_DSN` | Go server and native PostgreSQL admin | PostgreSQL only: explicit user/database/host/TLS URL, configured privately, never printed. PostgreSQL runtime refuses a nonempty `PHALANX_DB`; SQLite refuses PostgreSQL settings. See [the native reference](../server/internal/postgres/README.md). |
| `PHALANX_PG_MAX_CONNECTIONS` | Go server | PostgreSQL only: positive integer, default 8 physical connections per process including health/background jobs. |
| `PHALANX_LISTEN_MODE`, `PORT` | Go server | Default `local` needs explicit loopback host/port. Opt-in `container` needs PostgreSQL, rejects host/port flags and local-board authority, and binds `0.0.0.0` on `PORT` (default 8080). |
| `PHALANX_PG_BIN` | `phalanx-postgres` | PostgreSQL 17 tools directory for native backup/restore; never client database access. |
| `PHALANX_DB` | Server, `phalanx-server initialize`/`backup`/`restore` | Explicit absolute SQLite path. Go refuses missing or incompatible stores and never migrates at startup; `phalanx-server initialize` creates a new store offline and refuses existing files. |
| `PHALANX_HOME` | Direct discovery; API identity | Existing absolute muster directory, overridden by `--home` for clients. The API reports its configured home in `/v1/muster/status`; that identity must match the client's selected home. It does not choose `PHALANX_DB` or start any process. |
| `PHALANX_SHIFT_CONFIG` | `shift` | Explicit shift JSON path when `--config` is absent. Explicit config preserves existing layouts and does not load the discovered `private.env`; an explicit `--home` selects the muster layout instead. |
| `PHALANX_OWNER_TOKEN` | Server, owner CLI commands | Owner bearer token. |
| `PHALANX_RUNNER_TOKEN` | Server, Captain/reconciler commands | Trusted service bearer token; never given to writers. |
| `PHALANX_LOCAL_BOARD` | Server | Set to `1` only on a directly accessed, loopback-bound server to allow tokenless board reads and same-origin `/operator/api/` actions. Local Host and actual loopback peer are required; forwarding headers are rejected. All `/v1` writes retain bearer authorization. Leave unset on hosted servers, reverse proxies and tunnels. See [Work items](work-items.md#operator-work-board). |
| `PHALANX_GOOGLE_CLIENT_ID`, `PHALANX_GOOGLE_CLIENT_SECRET`, `PHALANX_GOOGLE_REDIRECT_URL`, `PHALANX_GOOGLE_ALLOWED_EMAILS`, `PHALANX_SESSION_SECRET` | Server | Optional Scribe Google sign-in; set all five or none. See [Google sign-in for Scribe](google-sign-in.md). |
| `PHALANX_GOOGLE_VIEWER_EMAILS` | Server | Optional comma-separated verified Google accounts (each optionally `email=subject`) that get read-only board access in Scribe; requires the five Google settings and must not repeat an owner email. See [read-only viewers](google-sign-in.md#read-only-viewers). |
| `PHALANX_GOOGLE_INTAKE_CLIENT_ID`, `PHALANX_GOOGLE_INTAKE_EMAILS` | Server | Optional; both or neither. See [ChatGPT dispatch](chatgpt-dispatch.md). |
| `PHALANX_API_URL` | Owner CLI commands | API base URL; defaults to `http://127.0.0.1:8000`. `--api-url` before the command overrides it. |
| `PHALANX_GITHUB_TOKEN` | Reconciler, `onboard`, `ingest-issue` | Local GitHub reads, onboarding CI discovery and issue import. Source issue fallback uses the same token and only writes where it already has permission. Direct writers publish using their configured Git/GitHub credentials. |
| `FORWARDED_ALLOW_IPS` | HTTP server | Trusted proxy peer IPs/networks; unset trusts only `127.0.0.1`, explicit empty trusts none, explicit `*` trusts all peers. Trusted forwarded scheme affects bearer same-origin checks and redirects, never tokenless local-board authority. |

### Local storage modes

SQLite is the default: run exactly one API per file under its service lock. Production uses
Cloud SQL via `PHALANX_STORAGE=postgres` and a private `PHALANX_POSTGRES_DSN` with
`PHALANX_DB` unset; local PostgreSQL 17 uses the same settings. Selecting PostgreSQL never
migrates SQLite. Initialize, import, back up and restore offline with the
[native admin](../server/internal/postgres/README.md#explicit-native-command); container
operation, connection budgets and drain are in [containers](../server/containers/README.md).
Arrange HTTPS before exposing the loopback server; rotate tokens by replacing environment
values and restarting.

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
| `repositories` | Registered repository ID to `checkout` and `base_branch`. An optional `post_merge_check` names the repository's [post-merge deployment check](direct-sessions.md#github-reconciliation). |
| `validation_policy` | Absolute path, outside every checkout, of the [validation policy](validation-policy.md). The reconciler runs local checks and observes required GitHub checks from this policy. Local failures are flags, not a gate. |
| `notify_command` | Executable and arguments, such as `["python", "notify.py"]`, receiving each reconciler owner-notify flag once as JSON on stdin. It runs without Phalanx token variables and has 30 seconds. Failures are printed as actionable errors. |

Keep the reconciler scratch directory outside mapped checkouts and private to its account.
The [shift config and charter](direct-path.md#run-a-captain-on-the-direct-path) define native
session launching. Writer concurrency is a persisted dispatch setting, not a charter or
reconciler key; see [settings and dispatch gates](../SPEC.md#settings-and-dispatch-gates).
The reconciler runs local checks serially and never configures publication or merging.

At the start of each pass, a running reconciler reloads the complete `repositories` map
from its config file. Add a verified checkout and `base_branch` there to begin observing a
newly onboarded repository; no service restart is needed, and the mapping takes effect on
the next pass. If a running execution has no mapping, the reconciler reports one bounded,
deduplicated error naming the repository and config path while continuing to observe mapped
repositories. Config reads are size-limited and validated before replacement. A missing,
partially written, ambiguous or invalid file leaves the last valid configuration in use and
reports a repairable error; fix the file and the next pass retries it. Changes outside
`repositories` (including API URL, reconciler identity, validation-policy path and notifier)
are not applied live; arrange a safe operator-controlled reconciler restart for those.

Writer credentials live only in the item's Git directory. Captains wake through their runtime
scheduler, not a CLI process.

The shift repository mapping may additionally specify `checks_environment`, the exact prepared
interpreter or command prefix included in writer kickoffs. It is not a runner validation-policy
command and need not be Python. See [npm launch provisioning](npm-provisioning.md).
