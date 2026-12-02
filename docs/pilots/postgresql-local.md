# Integrated local PostgreSQL acceptance

PG-07, item `8143b5349ee34847aa831a456cfafaf1`, execution
`2680431e2e554c0faa813495eaf93c0d`. This is a disposable synthetic acceptance
record, not permission to change an installation. No production data, live
runner, service, cloud resource, credential, DNS or billing configuration is
used or changed.

## Revision and evidence identity

The integrated starting revision is
`1702281ef50cdceae117935523b4840759d350fd`. PG-04, PG-05 and PG-06 were
actually merged before this run, not merely published. All six prerequisite
merge commits are ancestors, checked with `git merge-base --is-ancestor`.
[The sanitized evidence snapshot](postgresql-local-evidence.json) records the delivery mapping,
test identities, counts, source hashes and measurements.

The Windows host has the prepared CPython 3.14.10/Go 1.27.4 environment and
approved portable PostgreSQL 17.12 tools. Docker and Podman are **unavailable
on this host**. Container results come from the repository's existing
GitHub-hosted Ubuntu Linux/amd64 CI, not a local Windows emulation or a cloud
deployment. Run `46848950472` tested the exact integrated starting revision:
all fifteen jobs, including both mandatory PostgreSQL/container jobs and
Windows/macOS/Linux client shards, succeeded.

The pristine integrated Windows baseline passed **228 native test/subtest IDs
and 12 Python tests**. Its original cluster limit was 48, so its observed
16 runtime connections alone are **not** the required 24-slot budget proof.
The expanded test revision is
`aa0642423be7035c574e3be96bed84fc4f19e886`; only tests/evidence and operating
documentation change from the integrated runtime. Native SQLite is 3.54.1
(`modernc.org/sqlite` v1.63.0), retained Python admin SQLite is 3.53.1 and Git
is 2.56.1.windows.1. Physical SQLite schema remains 26; PostgreSQL ledger is 3.

## Acceptance matrix

The expanded Windows run passed **231 native IDs and 15 Python tests**, with
zero required skips. The full import/backup manifests and exact per-test
timings are in the snapshot. Baseline Linux had 228 native IDs and 12 Python
tests. Expanded Linux CI run `46857244154` passed **232 native IDs and 15
Python tests**, including the real Unix socket assertion, and all fifteen
mandatory jobs succeeded.

That PR run's head was `4a4dcc8c5487dee3a89f11e9041c09463989c35e`;
the actual checkout, binaries and API image identify GitHub synthetic merge
`015ef26fdc36444c4e571a1a3e5dec9f3d3aba60`. Its recorded parents are the
integrated main and that PR head; both checkout trees equal
`71c83070cf524a41f6d88654ad49e7730a2efe5d`. These identities are not
interchangeable. Later evidence-only commits still require fresh final-head CI
and independent approval before delivery.

The local Captain-module timeout remains an incomplete local result, **not an
optional safety test or a pass**. Complete current-source manifests for
Captain/recovery and dispatch/bootstrap modules were matched
against actual passing CI IDs separately on Windows, Ubuntu and macOS.
Every platform passed all **98** Captain IDs, manifest
`85f439dd4ab3169825c5ff530aa770e637affdca30d190f013c64651945dff1b`.
The snapshot retains all required module IDs/counts/digests and the local
discrepancies. The conditional full-local-suite rule was not triggered:
shared fixtures, dependencies, CI and production Python modules are unchanged.

| Hard requirement | Actual executable evidence | Result |
| --- | --- | --- |
| Actual prerequisite merges integrated | Six source ancestry checks; exact merged main baseline and all-job CI identity | PASS |
| Clean SQLite start without Google setup | New database/generated credentials; actual initialize/register/keyed intake; health, Scribe and bearer-free write refusal | PASS Windows |
| Clean PostgreSQL/container start | Existing exact-main Linux Compose acceptance: explicit migrator, restricted runtime role, new isolated volume, readiness refusal before initialization | PASS Linux CI |
| Unchanged Python HTTP client stack | `test_unchanged_cli_captain_writer_reconciler_and_scribe`: CLI intake, Captain lifecycle/launch, scoped work commands and real reconciler with synthetic provider | PASS Windows |
| End-to-end report, question/reply, restart, stale attempt | Same client test completes stored report after restarting both API processes; old attempt is refused; server-side result/version fences also run | PASS |
| Simulated observed PR and dependencies | Client/reconciler case releases actual-merge dependency; existing two-process case verifies ready, draft and checked-in ceilings | PASS |
| Two processes and repeatable races | `test_twenty_barrier_receipt_claim_capacity_replacement_and_result_races`, twenty controlled repetitions; unique writer/attempt/history/output and last-slot budgets | PASS |
| Physical connection budget | Actual database cap **24**, runtime peak **16**, whole-cluster clients **18** including two SQL controls; six reserve slots remain | PASS |
| Schema locking, isolation, parity and least privilege | Native schema inventory, ledger/refusal, typed-query parity, snapshot/admission/roles and SQLSTATE contention suites | PASS |
| Lossless payloads and canonical receipts | Unicode/NUL, null/absent/numbers, sparse order, projection parity and byte-exact historical receipts in native and HTTP import/round-trip tests | PASS |
| Kill before/after commit and unknown acknowledgement | Real process kill barriers and PostgreSQL wire-proxy COMMIT-tag loss; original-key reconciliation yields one receipt/mutation | PASS |
| Database restart and pool recovery | `test_postgres_restart_preserves_receipts_and_recovers_both_pools`, pool saturation/recovery and schema-lock/panic/connection-loss tests | PASS |
| Idle background persistence/replacement | Native half-batch/peer-startup and HTTP finalization-backoff/mid-refresh recovery; container TERM/KILL replacement completes one report and forty dependent refreshes without HTTP traffic | PASS |
| Statement/transaction/shutdown bounds | Native 5s/6s/precommit tests plus actual Linux PID-1 TERM and deliberately stalled-body deadline; total exit under 10s, configured drain deadline 8s | PASS Linux CI |
| Read-only non-root immutable image | Actual Linux image is scratch, UID/GID 65532, zero API mounts, packaged assets/CA roots and direct PID-1 executable; content-addressed image/tool versions retained | PASS Linux CI |
| TLS certificate verification | Real short-lived local certificate, encrypted admin/runtime connections, rejection of untrusted CA and wrong hostname | PASS Windows |
| Unix socket connection | `TestPostgresVerifiedTLSAndUnixSocket/unix_socket_runtime` executed against its own real PostgreSQL server | PASS Linux CI |
| Full synthetic conversion and half-import refusal | Native `TestSQLiteImportAtomicReplayAndCurrentDataBackup`: all thirty tables nonempty; ordered source/target digests match; injected halfway failure rolls back schema; exact-source replay and changed-source refusal | PASS |
| Current-state PostgreSQL backup/restore | Additional runtime writes, verified consistent archive, every table/sequence head and exact receipt survive new-target restore and HTTP restart; failed restore stays fenced | PASS |
| Unchanged original SQLite rollback | Original physical digest through conversion and logical fingerprint after reopen; original review-stage snapshot and receipt remain, later PostgreSQL report correctly absent | PASS |
| SQLite and client OS preservation | Windows admin/Scribe/writer/reconciler modules; actual complete module manifests in passing Windows/macOS/Linux shards and all native jobs; documentation guardrails | PASS; final head still gates merge |
| No hosting/cutover or retired Python HTTP | Only owned local fixtures, existing repo CI and Go HTTP; deferred hosting list below remains binding | Preserved boundary |

Expanded container evidence uses Docker Engine **29.4.2**, Compose **5.1.3**,
PostgreSQL **17.12** (Debian), Go **1.27.4**, `fsync=on` and database cap 24.
The actual API image is
`sha256:45ccbd1cd2aa7aa236ddf18dbc8aeed359a3ff55689c136da74f63feefadfd64`.
Measured signal-to-exit times were **0.104s TERM**, **0.113s KILL** and
**8.091s deadline TERM** (expected exit codes 0, 137 and 1).
Both graceful and forced replacement recovered exactly one report plus forty
dependent refreshes while idle. Whole-stack down/up preserved the recorded
report, receipt, history and execution hashes.

## Discrepancies and accountable fixes

The PG-07 writer owns these corrections and their reruns:

| Finding | Resolution and evidence |
| --- | --- |
| Existing PG checks used a 48-slot database and did not retain the complete import manifest in their summary. | Constrain the owned cluster to 24 and record runtime/whole-cluster physical counts, full thirty-table digests, sequences and current-state backup evidence. |
| Long Go JSON log frames split a single manifest line; parsing the first fragment failed before Python acceptance ran. | Reassemble output for the exact native test before parsing. Real failed-run output and focused split-marker/missing-evidence regressions demonstrate the correction; the incomplete run is not a pass. |
| The previous PG HTTP suite used APIClient but did not call the entire unchanged Python client stack. | Add actual CLI entrypoint, Captain registration/heartbeat/status/launch, scoped work CLI and `Reconciler.run_pass`; only the external GitHub provider is simulated. |
| Verified SQL TLS and Unix sockets lacked a real transport probe. | An owned native fixture generates a short-lived local test certificate, checks TLS/admin/runtime, rejects untrusted/wrong-host certificates and checks a real Unix socket on Linux. Windows cannot certify a Unix socket. |
| A 30-second transport-fixture setup timed out on the loaded Windows host. | Bound fixture initialization at 120 seconds with sanitized failure diagnostics; the service's 8-second drain and 10-second exit contracts are not relaxed. |
| PowerShell native-stderr handling interrupted the first module launcher; a later captured Captain-module run hit its 900-second outer limit. | Use direct unittest logging instead of pipe capture, retain failed-run identity and stop only the verified orphaned synthetic binary PID. Required results still need a successful rerun or actual mandatory CI proof. |

Baseline and expanded sets are intentionally **unmatched** because the latter
adds client, transport and evidence assertions. There is no throughput/timing
improvement claim, numeric gate waiver or reset optimization budget.
The baseline container's observed eight-second deadline exit was 8.103 seconds
including signal/exit overhead; this is total wall time, not an assertion that
the configured drain timer itself exceeded eight seconds. Graceful TERM was
0.106 seconds, forced KILL/replacement exit 0.117 seconds. Deadline expiry
correctly exited 1 rather than reporting graceful success.

## Reproduce safely

Use the prepared checks interpreter/Go prefix and approved PostgreSQL 17 tools;
do not install a substitute toolchain or use another installation's database.
From a clean checkout, build the revision-stamped native server into a private
temporary directory and follow the README SQLite quickstart with freshly
generated credentials, an unused loopback port and an explicit new database.
Clear inherited Phalanx and Google environment configuration first.
The quickstart's CLI `register` and keyed report `intake`, identical-key replay,
health, Scribe shell and unauthorized-write refusal are exercised independently.

For PostgreSQL, the checked-in acceptance runner creates and exclusively owns
its generated-credential cluster, initializes disposable databases, builds both
native binaries and stops/removes only its own fixtures. A prepared Go prefix
is supported:

```powershell
python tests\postgres_acceptance.py --pg-bin C:\approved-postgresql17\bin --output C:\private\new-proof --go-command powershell.exe --go-command=-NoProfile --go-command=-File --go-command C:\prepared\checks.ps1 --go-command go
```

In a prepared POSIX environment:

```sh
python tests/postgres_acceptance.py --pg-bin /usr/lib/postgresql/17/bin --output /tmp/new-phalanx-proof
```

The output directory must be new. A missing tool, wrong major, empty test set,
required skip or failed assertion fails acceptance. The Linux container job
runs the documented [Compose quickstart](../../server/containers/README.md)
on isolated volumes and loopback ports; no Google credentials or SDK are needed.
Retain the credential-free artifacts, never `compose.env` or a DSN.

## Recovery and support boundary

The original SQLite fixture is immutable through conversion. Its original
physical digest and logical source fingerprint are checked; reopening it shows
the old review stage and no later PostgreSQL report. That is a **pre-import
rollback rehearsal**, not current-data recovery.

PostgreSQL receives additional report/finalization writes before backup.
A verified native backup and restore into a different new database must retain
those later writes, all logical digests, sequence heads and receipt bytes.
An interrupted import must leave no usable half schema; incomplete restore
must remain fenced. Never clear a fence manually or substitute old SQLite for
post-import PostgreSQL state. See the [operator recovery procedure](../recovery.md).

Python HTTP stays retired. The same Go application and unchanged HTTP clients
serve SQLite and explicitly selected local PostgreSQL; no SQL reaches clients.
Multi-platform client CI remains mandatory. Container compatibility is only
local software evidence: real Cloud Run/Cloud SQL deployment, IAM, networking,
TLS setup, pricing/SLO, production backups and client cutover remain separately
authorized hosting work. Idle background liveness still needs instance CPU and
a minimum live instance in any future hosting design.
