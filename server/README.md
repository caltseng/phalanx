# Go HTTP server

The packaged Go server serves Phalanx's HTTP API and Scribe. Python clients,
the reconciler and offline server admin remain supported. Repository changes do not
upgrade a live installation. The service owner coordinates deployment and
rollback using verified packages and current data.

## Operate

Use [Install Phalanx](../docs/install.md) for a new installation,
[Resume an existing install](../docs/resume.md) for retained state, and
[deployment tooling](../docs/deployment.md) for supervised service ownership.
[Release and rehearsal](../docs/go-server-release.md) covers package verification,
backup, cutover and rollback. Never reset an existing database or generate
replacement credentials to repair startup.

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
| `PHALANX_STORAGE` | Default `sqlite` or explicitly selected local `postgres`; invalid values fail startup without probing another backend. |
| `PHALANX_LISTEN_MODE`, `PORT` | `local` (default) preserves explicit loopback arguments. Explicit `container` requires PostgreSQL, refuses `--host`/`--port` and trusted-local board mode, and binds `0.0.0.0` on decimal `PORT` 1..65535 (default 8080). |
| `PHALANX_DB` | In SQLite mode, absolute path to an existing regular database with the supported application identity, schema26 and DELETE journaling. Nonempty values conflict with PostgreSQL mode. |
| `PHALANX_POSTGRES_DSN` | Required in PostgreSQL mode; explicit PostgreSQL 17 connection URL with user, database, host and TLS policy. Conflicts with SQLite selection; never logged or returned. |
| `PHALANX_PG_MAX_CONNECTIONS` | PostgreSQL only: positive integer, default 8 physical connections total per process, including health and durable jobs. |
| `PHALANX_OWNER_TOKEN`, `PHALANX_RUNNER_TOKEN` | Distinct stored credentials, each at least 32 URL-safe characters; never commit or print them. |
| `PHALANX_GOOGLE_CLIENT_ID`, `PHALANX_GOOGLE_CLIENT_SECRET`, `PHALANX_GOOGLE_REDIRECT_URL`, `PHALANX_GOOGLE_ALLOWED_EMAILS`, `PHALANX_SESSION_SECRET` | Optional Scribe Google sign-in; all five or none, or startup fails. See [Google sign-in for Scribe](../docs/google-sign-in.md). |
| `PHALANX_GOOGLE_VIEWER_EMAILS` | Optional read-only Scribe viewers; requires Google sign-in. See [read-only viewers](../docs/google-sign-in.md#read-only-viewers). |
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
`python -m phalanx server initialize` with a new absolute `PHALANX_DB`; this
offline admin command refuses existing files and starts no HTTP process.

In SQLite mode the database-adjacent OS lock covers the entire server lifetime. Shutdown stops
admission, drains dispatched HTTP operations and durable background work, closes
database connections, then releases ownership. Caller disconnect does not cancel
accepted work. After forced termination or an unknown commit, reconcile receipts
and current state before retrying; do not restore an old data snapshot.

HTTP framing, connection handling and header limits use Go's `net/http` defaults,
with a 10-second request-header timeout and a 5-second keep-alive idle timeout.
Routes match their documented paths exactly; alternate trailing-slash paths
return 404 rather than redirecting. Request bodies are decoded as JSON without
echoing non-JSON input. Application responses use native typed values and are
encoded once. Keyed mutations store those encoded bytes and replay them verbatim.

## Local PostgreSQL

The separate `cmd/phalanx-postgres` command implements explicit PostgreSQL 17
`initialize`, `migrate`, `version`, `import-sqlite`, `backup` and `restore` operations with pinned pgx/database-sql,
checksummed migrations, lossless byte storage and transactional advisory locking.
See its [schema/admin reference](internal/postgres/README.md) for private DSN
selection, nonempty/partial refusal, least-privilege roles, the exhaustive
schema26 mapping and disposable real-PostgreSQL tests.

The HTTP executable can explicitly open an existing compatible PostgreSQL store
with `PHALANX_STORAGE=postgres`, `PHALANX_POSTGRES_DSN` privately configured and
`PHALANX_DB` unset. Keep the existing loopback host/port/assets arguments. No
local database lock is acquired; independent API processes serialize mutations
with a PostgreSQL advisory transaction lock. A deployment-managed launch
(`python -m phalanx deploy run server`) additionally holds a deployment-scoped file
lock, so one deployment starts one API. One bounded pool serves all reads,
writes, health and jobs. Acquisition is bounded by four seconds and lock waits
by two seconds. Reads are read-only repeatable snapshots; writes are READ
COMMITTED and acquire global admission before domain reads. The PostgreSQL 17
and UTF8 server check runs once at open. Schema compatibility and the restore
fence are rechecked in one query inside every transaction under a pre-BEGIN
shared session lock, so a read issues at most five statements.
Connections with uncertain COMMIT/rollback/unlock are discarded.

The admin command does not start HTTP or replace canonical Python SQLite
administration; run it directly for PostgreSQL.
See the [import/recovery procedure](../docs/recovery.md#local-postgresql-offline-recovery).
The [disposable container workflow](containers/README.md) provides pinned
non-root read-only Linux/amd64 images, explicit migration, isolated Compose and
PowerShell/POSIX clean-start instructions. Container-only SIGTERM admission/drain
and PostgreSQL deadlines are documented there; the default local lifecycle is
unchanged. The [local PostgreSQL pilot](../docs/pilots/postgresql-local.md) records
integrated acceptance and the untested hosting boundary.
No supervisor, runner, live store or service is changed by selecting
PostgreSQL in a disposable test process.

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

| Code | Responsibility |
| --- | --- |
| `internal/httpapi` | HTTP transport, authentication, validation projection and Scribe assets. |
| `internal/contract` | Native JSON/RFC3339 validation, loc/msg issues and receipt digest canonicalization. |
| `internal/application` | Atomic domain operations, receipts, injected clock and durable jobs. |
| `internal/storage` | Backend-neutral typed records, `Store`/`Tx` callbacks and operations, filter parameters and storage errors. |
| `internal/sqlite` | Default supported local backend: schema26 SQL/operator matching, driver-error translation, admission, connection pools and transaction outcomes. |
| `internal/postgres`, `cmd/phalanx-postgres` | PostgreSQL 17 local backend, bounded transaction engine and explicit schema/admin tooling, with domain decisions retained in the shared application. |
| `internal/instancelock` | Cross-platform exclusive server ownership. |
| `internal/testdb` | Disposable test schemas and fixture connections, never production initialization. |
| `package.py` | Deterministic server-only release packaging. |

HTTP handlers share the request preamble for idempotency headers and required
bodies, preserving path/header/body issue ordering. Contract text validators
reference package-scoped compiled patterns with their original public spelling.

Application/HTTP code uses only the typed storage contract, never SQL or driver
errors. PostgreSQL invariants are in its
[schema and runtime contract](internal/postgres/README.md).

Keep provider calls and native-session work outside database transactions.
Preserve authorization, receipt bytes, unknown-commit reporting and ownership
through drain. See [architecture](../docs/architecture.md) for the wider system.
