# Go HTTP server

The packaged Go server serves Phalanx's HTTP API and Scribe. Python clients,
the reconciler and offline server admin remain supported. Repository changes do not
upgrade a live installation. The service owner coordinates deployment and
rollback using verified packages and current data.

## Operate

Use [Install Phalanx](../docs/install.md) for a new installation,
[Resume an existing install](../docs/resume.md) for retained state, and
[deployment](../docs/deployment.md) for upgrades, rollback and supervised service
ownership. Never reset an existing database or generate replacement credentials to
repair startup.

The production entrypoint is `cmd/phalanx-server`. A verified package contains
the executable and its sibling `assets` directory. With the stored environment
configured, a foreground PowerShell launch is:

```powershell
& "C:\packages\reviewed\phalanx-server.exe" --host 127.0.0.1 --port 8000 --assets "C:\packages\reviewed\assets"
Invoke-RestMethod http://127.0.0.1:8000/health
```

Run the health probe in a second shell while the foreground process is running.
Replace both package paths with the verified extracted package. On macOS/Linux,
use native paths and omit `.exe`. `--host`, `--port` and the absolute `--assets`
path are required in default local mode. The host must be loopback; remote access uses the existing
HTTPS proxy. `--version` prints credential-free build identity without starting
the server.

For supervised operation, `python -m phalanx deploy run ... server` selects Go
and requires an absolute `server.go_binary` or `--go-binary`. Explicit saved or
CLI Python selections fail with migration guidance; there is no fallback.

| Environment | Requirement |
| --- | --- |
| `PHALANX_STORAGE` | Default `sqlite` or explicit `postgres`; invalid values fail startup without probing another backend. |
| `PHALANX_LISTEN_MODE`, `PORT` | `local` (default) preserves explicit loopback arguments. Explicit `container` requires PostgreSQL, refuses `--host`/`--port` and trusted-local board mode, and binds `0.0.0.0` on decimal `PORT` 1..65535 (default 8080). |
| `PHALANX_DB` | In SQLite mode, absolute path to an existing regular database with the supported application identity, schema30 and DELETE journaling. Nonempty values conflict with PostgreSQL mode. |
| `PHALANX_POSTGRES_DSN` | Required in PostgreSQL mode; explicit PostgreSQL 17 connection URL with user, database, host and TLS policy. Conflicts with SQLite selection; never logged or returned. |
| `PHALANX_PG_MAX_CONNECTIONS` | PostgreSQL only: positive integer, default 8 physical connections total per process, including health and durable jobs. |
| `PHALANX_OWNER_TOKEN`, `PHALANX_RUNNER_TOKEN` | Distinct stored credentials, each at least 32 URL-safe characters; never commit or print them. |
| `PHALANX_GOOGLE_CLIENT_ID`, `PHALANX_GOOGLE_CLIENT_SECRET`, `PHALANX_GOOGLE_REDIRECT_URL`, `PHALANX_GOOGLE_ALLOWED_EMAILS`, `PHALANX_SESSION_SECRET` | Optional Scribe Google sign-in; all five or none, or startup fails. See [Google sign-in for Scribe](../docs/google-sign-in.md). |
| `PHALANX_GOOGLE_VIEWER_EMAILS` | Optional read-only Scribe viewers; requires Google sign-in. See [read-only viewers](../docs/google-sign-in.md#read-only-viewers). |
| `PHALANX_GOOGLE_INTAKE_CLIENT_ID`, `PHALANX_GOOGLE_INTAKE_EMAILS` | Optional Google access-token intake (intake routes only); both or neither, or startup fails. See [ChatGPT dispatch](../docs/chatgpt-dispatch.md). |
| `PHALANX_MAINTENANCE_*` | Opt-in protected maintenance receiver; all or none, or startup fails. See [maintenance receiver](#maintenance-receiver). |
| `PHALANX_HOME` | Existing muster location for client identity. Expanded absolute paths are filesystem-resolved; unset or relative values report no home. |
| `PHALANX_LOCAL_BOARD` | Unset or `0` by default. `1` enables the directly accessed loopback-only board; never enable behind a proxy or tunnel. |
| `FORWARDED_ALLOW_IPS` | Trusted proxy peers, default `127.0.0.1`; an explicit empty value trusts none. Forwarding never grants anonymous board access or bearer authority. |

See [configuration](../docs/configuration.md) and
[local-board security](../docs/work-items.md#operator-work-board) for details.
The board is at `/operator/`; authenticated routes are documented in
[the API reference](../docs/api.md). Native JSON/RFC3339 validation uses HTTP 422
`detail` entries with `loc` and `msg`; see [request validation](../docs/api.md#request-validation).

Go refuses missing or unsupported stores and performs no initialization or
migration. Only a **new** installation uses
`phalanx-server initialize` with a new absolute `PHALANX_DB`; this
offline admin subcommand refuses existing files and starts no HTTP process.

In SQLite mode the database-adjacent OS lock covers the entire server lifetime. Shutdown stops
admission, drains dispatched HTTP operations and durable background work, closes
database connections, then releases ownership. Caller disconnect does not cancel
accepted work. After forced termination or an unknown commit, reconcile receipts
and current state before retrying; do not restore an old data snapshot.

### HTTP transport compatibility

Go rejects malformed requests before routing, authentication or storage, with
no durable effects. The response is UTF-8 plain-text HTTP/1.1 400 (501 for
unsupported transfer encoding), includes `Connection: close`, and closes the
connection.

Parsed HTTP/1.0 requests default to HTTP/1.1 responses with `Connection: close`.
A hostless HTTP/1.0 `GET /health` may return HTTP/1.0 200 without an explicit
`Connection` header and with unchanged health JSON. Only generated Date,
Server, length and chunking may otherwise differ.

### Build a package

From a clean reviewed checkout, record `git rev-parse HEAD`, then from `server` with
the prepared Go 1.27.4 checks prefix:

```text
go mod verify
go build -trimpath -buildvcs=false -ldflags "-X main.revision=<full-revision>" -o <outside-checkout>\phalanx-server.exe ./cmd/phalanx-server
```

`go mod verify` skips the [patched `golang.org/x/sys` copy](third_party/README.md);
`go test ./internal/syscallsafety` checks it. From the repository root, with the
prepared Python checks prefix:

```text
scripts\server_package.py --binary <outside-checkout>\phalanx-server.exe --output <new-outside-checkout-directory>
scripts\server_release.py --package <package.zip> --output <new-outside-checkout-evidence-directory>
```

Packaging requires an immutable revision and unchanged release sources. The binary's
Go version and SQLite schema version must match `go.mod` and `internal/sqlite/schema.sql`
at that revision. The ZIP holds the binary, assets, modules, client/admin lockfile and
checksums, never databases, configuration or credentials. `scripts/server_release.py` verifies the
package and runs the Go-backed regressions against the extracted binary. On POSIX,
omit `.exe` and use native separators.

## PostgreSQL

PostgreSQL is the production backend. The server opens an existing compatible store
with `PHALANX_STORAGE=postgres`, `PHALANX_POSTGRES_DSN` and `PHALANX_DB` unset;
schema administration, roles and grants are in the
[PostgreSQL reference](internal/postgres/README.md), and disposable local
containers in the [container workflow](containers/README.md).

### Maintenance receiver

The protected `POST /internal/maintenance` receiver is opt-in. With the receiver
enabled, `PHALANX_MAINTENANCE_MODE=receiver-only` (also the default when the mode
is unset) keeps both background loops and disables ordinary request producers.
Use this mode to establish that both senders can reach the stable receiver.
`PHALANX_MAINTENANCE_RECEIVER=1` requires container mode and all of
`PHALANX_MAINTENANCE_AUDIENCE` (the canonical `https://<service>.run.app` origin),
`PHALANX_MAINTENANCE_QUEUE` (`projects/<p>/locations/<l>/queues/<q>`), and
`PHALANX_MAINTENANCE_TASK_IDENTITY` and `PHALANX_MAINTENANCE_SCHEDULER_IDENTITY`: two
distinct service accounts in the queue's project as `email=google-subject`. Any
setting without the switch fails startup. When off, the path is an ordinary 404.

`PHALANX_MAINTENANCE_MODE=external` also requires a positive
`PHALANX_MAINTENANCE_AUDIT_EPOCH`, set once per logical rollout and advanced on
restore. External mode skips both loops and coalesces durable writes into
post-commit wakes before the first response write, including through MCP and
operator routes. The first admitted response (including `/health`) also offers
startup work, unless an authenticated maintenance request takes that hint first.
Ordinary wake failures are logged without changing API results; the independent
five-minute Scheduler sweep recovers missed handoffs. See the
[scale-to-zero plan](../docs/cloud-run-scale-to-zero.md) for rollout gates.
Do not enable external mode before the sweep and stable task target are working.

The path sits outside the route table, so MCP, owner and runner credentials cannot
reach it. It accepts only an RS256 Google-signed ID token for exactly the configured
origin from the pinned Cloud Tasks identity, with one 32-hex task name and the
configured queue, or from the pinned Cloud Scheduler identity without task headers.
Bodies, queries and `X-Serverless-Authorization` are refused. Signing keys are
cached from Google's JWKS and fail closed when they cannot be refreshed.

A wake carries no data. It claims the fenced drain, runs the bounded maintenance
units under the fence, finishes, and creates any successor through Cloud Tasks
under the reserved name with the runtime's metadata credentials. It answers 204 only
after processing and a confirmed handoff, or for a stale or overlapping delivery;
failures release the drain and answer a retryable 503 without tokens in logs.
Shutdown stops starting units but still finishes and hands off.

## Contribute

Follow [repository instructions](../AGENTS.md) and
[Develop Phalanx](../docs/development.md) for targeted checks and shared fixtures.
Use the repository's prepared checks environment, not another checkout or a
replacement toolchain. Go and dependencies are pinned in [go.mod](go.mod) and
[go.sum](go.sum); `GOTOOLCHAIN=local` prevents implicit compiler replacement.
`golang.org/x/sys` is replaced by a [patched copy](third_party/README.md) that fixes
a Windows argument-lifetime crash; its tests check it against the upstream release.
From `server`, append the appropriate commands to that environment:

```text
go mod verify
go build -trimpath -buildvcs=false ./...
go vet ./...
go test ./...
```

Native Go tests use disposable Go-owned schemas and need no Python runtime or
generated source manifest. Python HTTP/client integration tests use the real Go
production executable through `PHALANX_TEST_SERVER`, with packaged sibling
assets. CI covers Windows, Linux and macOS; Unix race checks and runtime-safety
jobs feed the required `Tests` aggregate. A Windows environment without CGO and a
C compiler cannot provide a local race-check result.

[`openapi.json`](internal/httpapi/contract-docs/openapi.json) is indented with sorted keys so
that unrelated API changes merge cleanly. After editing it, or resolving a conflict in it, run
`go test ./internal/httpapi -run TestOpenAPIFormat -update` to restore that format.

Package ownership is described in [architecture](../docs/architecture.md).
Application/HTTP code uses only the typed storage contract, never SQL or driver
errors. Keep provider calls and native-session work outside database transactions.
Preserve authorization, receipt bytes, unknown-commit reporting and ownership
through drain.
