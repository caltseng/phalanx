# Disposable local PostgreSQL/API containers

This is the disposable **local PostgreSQL workflow**, not a live-service installer.
It never changes an existing muster, service, supervisor, token, Docker context,
or listener. The [local PostgreSQL pilot](../../docs/pilots/postgresql-local.md) records its
integrated acceptance alongside native client/import/recovery evidence.
Local emulation is **not Cloud Run or Cloud SQL validation**.

## Prerequisites and clean start

Use a clean checkout, Git, Python 3.12+ (standard library only), Docker Engine
running **Linux containers**, Compose v2, and access to the pinned public Docker
Hub images and Go modules. No Google account, SDK, credentials, connector,
cloud resources, or Google Cloud API access is required. The Windows host needs
an already configured Linux-container Engine; this workflow installs nothing.
Docker-free native checks still use the repository's prepared Go environment.

Choose a **new private directory outside the checkout** for generated,
harness-only credentials. On Windows protect it with your normal private user
directory ACL; POSIX creation uses directory mode 0700 and file mode 0600.
Do not print, upload, commit or reuse `compose.env`. Neither host Phalanx tokens
nor Docker registry credentials are discovered: Docker uses a new empty config
and an explicit local socket/pipe, not a remote/current context.
Loopback HTTP probes/intake ignore ambient proxies and never follow redirects.
All Compose interpolation names are removed from the inherited process
environment, so ambient credentials, ports or revisions cannot override the
explicit private generated env file.

PowerShell, from the checkout root:

```powershell
$state = Join-Path $env:TEMP ("phalanx-pg05-" + [guid]::NewGuid())
python server\containers\harness.py init --state $state --api-port 18080 --pg-port 15432
if ($LASTEXITCODE -ne 0) { throw "Disposable container initialization failed" }
Invoke-RestMethod http://127.0.0.1:18080/health
python server\containers\harness.py smoke --state $state
if ($LASTEXITCODE -ne 0) { throw "Authenticated synthetic intake failed" }
python server\containers\harness.py down --state $state
python server\containers\harness.py up --state $state
if ($LASTEXITCODE -ne 0) { throw "Retained-volume restart failed" }
python server\containers\harness.py smoke --state $state
```

POSIX shell, from the checkout root:

```sh
set -eu
state="${TMPDIR:-/tmp}/phalanx-pg05-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
python3 server/containers/harness.py init --state "$state" --api-port 18080 --pg-port 15432
curl --fail http://127.0.0.1:18080/health
python3 server/containers/harness.py smoke --state "$state"
python3 server/containers/harness.py down --state "$state"
python3 server/containers/harness.py up --state "$state"
python3 server/containers/harness.py smoke --state "$state"
```

The last smoke replays the **same authenticated intake key** and prints the
same synthetic item ID. `/health` retains `{"status":"ok"}`. Use the private
generated owner token for other existing bearer HTTP routes; the board does
not gain tokenless local authority. Never copy a real installation's token.
Ports must be unused; `init` preflights both and Docker must bind them
exclusively. On retained-volume `up`, Docker performs the bind check directly,
so just-closed connections in TIME_WAIT are not mistaken for another listener.
A race, occupied port or missing prerequisite fails visibly, never stops another
listener. Use different explicit ports rather than taking over an occupied one.

`init` builds the image, starts the empty database, runs the **explicit one-shot
migrator**, creates the isolated least-privilege runtime role with the documented
grants, then starts the API. It refuses an existing state directory; native
initialization refuses nonempty schemas. After a partial failure, inspect that
specific disposable harness, then explicitly destroy its volume and use a new
state directory; do not retry initialization against retained data.
`up` does **not** initialize, migrate, repair or regenerate credentials.

Compose publishes PostgreSQL and API only on host loopback. Within the isolated
project the API/migrator share PostgreSQL's network namespace, so the explicitly
plaintext development DSN remains literal loopback. This is not a production
network/TLS pattern; remote PostgreSQL requires certificate-verified TLS.
PostgreSQL alone mounts the project-scoped named `data` volume. The non-root
API has **zero mounts**, a read-only scratch root, packaged CA certificates,
executable and Scribe assets, no shell/Python, and no durable filesystem state.
The API never receives the admin DSN. No host muster or credential directories
are mounted.
Both native images carry the source revision; the migrator reports its current
embedded ledger through `--build-info`. Runtime grants exclude mutation of the
migration ledger and SQLite import receipt. No schema version is hardcoded in
the harness, and no existing migration is edited.

`down` retains the named volume, reports, jobs, receipt bytes and history.
Only when deliberately discarding **this synthetic harness's data**, run:

```powershell
python server\containers\harness.py destroy --state $state --confirm-disposable-volume
```

```sh
python3 server/containers/harness.py destroy --state "$state" --confirm-disposable-volume
```

Cleanup uses only the random project recorded in that directory, never prune,
wildcards or another project's volumes. Retain the private directory until
cleanup succeeds, then remove its individual generated files using your OS's
normal private-file handling. It is not production backup/restore tooling.

## Container lifecycle and evidence

`PHALANX_LISTEN_MODE=container` requires explicit PostgreSQL and packaged assets,
rejects all `--host`/`--port` flags and `PHALANX_LOCAL_BOARD=1`, and listens on
`0.0.0.0:$PORT` (default 8080, decimal 1..65535). Startup validates the current
ledger, connectivity and assets before accepting HTTP; it never migrates.
Container/proxy loopback and forged Host/origin/forwarded headers confer no
bearer authority.

PID 1 receives SIGTERM directly, stops HTTP/job admission, and drains for at
most **8 seconds**. Remaining service-owned operation contexts are cancelled,
active connections closed, and pool close gets at most one further second,
leaving headroom within the **10-second** exit ceiling. Drain/pool-close expiry
is a visible nonzero exit, not claimed graceful success. PostgreSQL statements
are bounded at **5 seconds**, total transaction operations at **6 seconds**,
with server-side PostgreSQL 17 transaction timeout as well as a service-owned
deadline. Cleanup is separately bounded at 750ms. Caller disconnect does not
cancel accepted work. Cancellation known before COMMIT rolls back; a missing
COMMIT acknowledgement remains unknown and requires original-receipt/current-
state reconciliation, never blind callback replay.

Default `local` mode preserves explicit loopback arguments, SQLite sole-service
lock/supervisor ownership and unbounded graceful drain. Local PostgreSQL keeps
its existing profile too. Selecting this harness changes no running service.

The required `Container lifecycle (Linux amd64)` CI job runs
`test_acceptance.py` on a GitHub-hosted Ubuntu runner. It checks startup refusal,
read-only/non-root/no-mount execution, real PID-1 SIGTERM and SIGKILL replacement,
the actual 8s/10s bounds, idle finalization and dependency refresh with persisted
pending intents, byte-exact receipt replay, and whole-stack down/up data hashes.
It also runs the native PostgreSQL statement/transaction/COMMIT-recovery tests
against its isolated PostgreSQL 17. Credential-free timing/identity/state hashes
and native test IDs/durations are retained as the `container-lifecycle` artifact.
The fixture removes only its own volume even on failure. Native cancellation
tests run independently in the existing cross-platform Go checks.

The builder and PostgreSQL image are pinned by immutable digest and
Linux/amd64 platform. Refresh to maintained patch images in a reviewed PR;
resolve public registry digests, retain the major/toolchain contract and rerun
the entire container acceptance job. No automatic mutable-tag refresh is used.

## Hosting boundary

The maintainer's production API runs on Google Cloud Run with Cloud SQL
PostgreSQL 17, operator-managed since the 2026-12-03 cutover
([storage and deployment modes](../../README.md#storage-and-deployment-modes)).
This harness neither provisions nor validates that deployment: Cloud Run/Cloud SQL
attachment, IAM, secrets, billing and production data are managed by the
operator outside this repository; main commits roll out through the
[deploy workflow](../../docs/deployment.md#automatic-cloud-run-deployment).

Any hosted deployment's background loops need **instance-based CPU and at least
one minimum instance**. Request-only CPU or scale-to-zero cannot guarantee idle
completion.

Budget database connections across **overlapping revisions**, not only steady
instances: `overlapping instances * runtime cap + admin connections + reserve`
must fit the database limit. The local example is `2 * 8 + 2 + 6 = 24`; each API
has one eight-connection pool including health/background traffic, the explicit
admin has at most two connections, and PostgreSQL caps at 24. This example does
not set or verify a Cloud SQL tier, autoscaling limit, instance count or price;
those are operator hosting choices recorded outside this repository.
