# Integrated local PostgreSQL acceptance

Disposable synthetic acceptance of explicit local PostgreSQL 17 beside default
SQLite (item `8143b5349ee34847aa831a456cfafaf1`). It is not permission to change
an installation: no production data, live runner, service, cloud resource,
credential, DNS or billing configuration was used or changed. The per-run
evidence is the CI `postgres-proof` artifact, not a committed snapshot.

## Identity

- Integrated starting revision `1702281ef50cdceae117935523b4840759d350fd`,
  with every prerequisite merge an ancestor; all fifteen CI jobs passed
  (run `46848950472`).
- Expanded test revision `aa0642423be7035c574e3be96bed84fc4f19e886`
  (tests and docs only). Windows passed 231 native IDs and 15 Python tests;
  Linux CI run `46857244154` passed 232 native IDs and 15 Python tests, with zero
  required skips. All 98 Captain IDs passed on Windows, Ubuntu and macOS CI.
- Tools: Go 1.27.4, PostgreSQL 17.12, Docker Engine 29.4.2, Compose 5.1.3.
  Docker was unavailable on the Windows host, so container results come from
  GitHub-hosted Ubuntu CI. SQLite schema stays 26; PostgreSQL ledger is 3.

## Results

| Requirement | Evidence | Result |
| --- | --- | --- |
| Clean SQLite and PostgreSQL/container starts | Fresh initialize/register/intake; Compose migrator, restricted runtime role, readiness refused before initialization | PASS |
| Unchanged Python clients end to end | CLI, Captain, scoped work commands and real reconciler; report, question/reply, restart, stale-attempt refusal, dependency release | PASS |
| Two processes and races | Twenty barrier repetitions of claim/capacity/replacement/result races | PASS |
| Connection budget | Database cap 24, runtime peak 16, whole cluster 18 | PASS |
| Locking, parity, least privilege, lossless payloads | Schema/ledger, typed-query parity, snapshots, roles, SQLSTATE contention, byte-exact receipts | PASS |
| Crash, lost COMMIT and database restart | Process kills, wire-proxy COMMIT loss, restart with pool recovery; one receipt per key | PASS |
| Idle background work and shutdown bounds | Container TERM/KILL replacement finished queued work; exit under 10s with an 8s drain | PASS Linux CI |
| Read-only non-root image, TLS, Unix socket | Scratch image UID 65532 with no mounts; verified TLS rejects bad CA/host; real Unix socket | PASS |
| Import, backup/restore, original SQLite | Thirty-table atomic import with half-import rollback; later writes survive restore; failed restore stays fenced; original SQLite unchanged | PASS |

The initial run found gaps (a 48-slot cluster, split log frames, an incomplete
client stack, no transport probe, slow fixture setup); each was fixed and rerun
before the PASS results above. Baseline and expanded test sets are unmatched,
and no timing improvement is claimed.

## Reproduce

Use the prepared checks environment and approved PostgreSQL 17 tools. The runner
owns its generated-credential cluster and removes only its own fixtures; the
output directory must be new.

```powershell
python tests\postgres_acceptance.py --pg-bin C:\approved-postgresql17\bin --output C:\private\phalanx-proof --go-command powershell.exe --go-command=-NoProfile --go-command=-File --go-command C:\prepared\checks.ps1 --go-command go
```

```sh
python tests/postgres_acceptance.py --pg-bin /usr/lib/postgresql/17/bin --output /tmp/new-phalanx-proof
```

A missing tool, wrong major, empty test set, required skip or failed assertion
fails acceptance. The Linux container job runs the
[Compose quickstart](../../server/containers/README.md) on isolated volumes.

## Boundary

Reopening original SQLite is a pre-import rollback only; later PostgreSQL writes
need the verified backup/restore in [recovery](../../server/internal/postgres/README.md#offline-recovery).
Container compatibility is local software evidence only and does not validate the
hosted deployment. The production Cloud Run + Cloud SQL cutover happened on
2026-12-03 and is operator-managed outside this repository
([storage and deployment modes](../../README.md#storage-and-deployment-modes));
verified production backup/restore remains PH-20 acceptance work. Idle background work
needs instance CPU and a minimum live instance in any hosting design.