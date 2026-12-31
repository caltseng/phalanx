# Disposable local PostgreSQL/API containers

This is a disposable local PostgreSQL workflow, not a live-service installer. It
never changes an existing muster, service, supervisor, token, Docker context or
listener, and it does not provision or validate a hosted deployment.

## Prerequisites and clean start

Use a clean checkout, Git, Python 3.12+, Docker Engine running **Linux containers**
and Compose v2, with access to the pinned public images and Go modules. No cloud
account or credentials are needed.

Choose a **new private directory outside the checkout** for the generated,
harness-only credentials. Do not print, upload, commit or reuse its `compose.env`,
and never copy a real installation's token into it.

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

`init` builds the image, initializes the empty database, runs the explicit
migrator, creates the least-privilege runtime role and starts the API on host
loopback. It refuses an existing state directory; after a partial failure,
destroy that harness and use a new directory rather than retrying. `up` never
initializes, migrates or regenerates credentials. The last smoke replays the
same authenticated intake key and prints the same synthetic item ID. Ports must
be unused; pick different ports rather than taking over an occupied one.

`down` retains the named volume. Only when deliberately discarding **this
synthetic harness's data**, run:

```powershell
python server\containers\harness.py destroy --state $state --confirm-disposable-volume
```

```sh
python3 server/containers/harness.py destroy --state "$state" --confirm-disposable-volume
```

Cleanup touches only the project recorded in that directory. Remove the private
directory after cleanup succeeds. This is not backup/restore tooling.

The required Linux **Container lifecycle** CI job runs both lifecycle suites,
uploads their measurements, then runs the harness safety tests separately.

## Hosting boundary

Hosted deployments are operator-managed; see
[storage and deployment modes](../../README.md#storage-and-deployment-modes) and the
[deploy workflow](../../docs/deployment.md#automatic-cloud-run-deployment). Their
background loops need **instance-based CPU and at least one minimum instance**;
request-only CPU or scale-to-zero cannot guarantee idle completion. On SIGTERM,
container mode drains accepted work for at most eight seconds and exits within
ten; expiry is a visible failure that requires receipt reconciliation.

Budget database connections across **overlapping revisions**, not only steady
instances. For a hosted rollout, use the [SQL overlap gate](../../docs/cloud-run-maintenance-rollout.md#sql-overlap-gate)
to account for idle revisions, admin and sampler clients, platform clients and
PostgreSQL reserves. The local example is `2 * 8 + 2 + 6 = 24`; each API
has one eight-connection pool including health/background traffic, the explicit
admin has at most two connections, and PostgreSQL caps at 24. This example does
not set a Cloud SQL tier, autoscaling limit or instance count.
