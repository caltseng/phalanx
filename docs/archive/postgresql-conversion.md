# Native Go PostgreSQL conversion: executable plan

**Archived 2026-12-02: the plan is finished.** Current operation is in
[configuration](../configuration.md#local-storage-modes) and
[recovery](../../server/internal/postgres/README.md#offline-recovery); the decision is
row 99 in [decisions](../decisions.md). Commands and links below record the
planning and delivery revisions, not current instructions.

**Status at archive: local conversion implemented and integrated acceptance recorded in
[the PG-07 pilot](../pilots/postgresql-local.md).** SQLite remains the default;
PostgreSQL 17 is an additional explicit local mode. PG-01 through PG-06 are
merged prerequisites; PG-07 supplies the reproducible acceptance matrix and
sanitized delivery/evidence mapping. Its completion still means verified merge
into `main`, not publication alone. Hosting, installation adoption and real
client cutover remain outside this conversion.

The original plan item `46c6ea6414164f1582ab1be0229aa2a0` and
[intake manifest](postgresql-work-items.json) below are retained as design/intake
history, not instructions to recreate admitted work. The baseline descriptions
refer to the planning revision; operating guidance is in the linked current guides.

The owner's selected direction is **Cloud Run + PostgreSQL, with local
development preserved**. Return the persisted plan and manifest to the originating coordinator
for ordinary owner-authenticated intake, then execute eligible work through the
Captain without repeated routine approval. This plan is not a new credential,
intake delegation, deployment permission, or independent-review receipt.

## Baseline and implementation map

Inspected `main` on 2026-12-02 UTC at
`4418fc84b8f9bfe6cdea4d271903dadc94e256e9` (not the initial intake's older
`edcdf6b`). The database is still SQLite schema26, application ID `0x50484c58`.
Each implementation item must reconcile subsequent main changes before editing;
the contracts below, not a frozen copy of this revision, govern conversion.
Typed query files formerly under `internal/sqlite` now live in the shared
`internal/sqlstore` layer; the corresponding links below point to their current
locations. SQLite and PostgreSQL keep their physical transaction engines.

| Current source | Conversion impact |
| --- | --- |
| [`main.go`](../../server/cmd/phalanx-server/main.go), [`server/README.md`](../../server/README.md) | Go opens an existing SQLite file, holds a database-adjacent OS instance lock, requires a loopback host and explicit port, starts reconciliation and background loops, and drains without a deadline. Neither PostgreSQL nor a Cloud Run listener exists yet. |
| [`sqlite/store.go`](../../server/internal/sqlite/store.go), [`gate.go`](../../server/internal/sqlite/gate.go) | Read/write SQL pools, DELETE/EXTRA/FK, four-second admission, two-second busy bound, `BEGIN IMMEDIATE`, consistent read snapshots and explicit unknown commit. Idle handles are bounded, active connections are not. |
| [`application.go`](../../server/internal/application/application.go), [`http.go`](../../server/internal/httpapi/http.go) | Application and transport import concrete SQLite types/errors; transaction callbacks use `*sqlite.Tx`. Authentication, JSON validation and historical request digests must not become backend-dependent. HTTP-dispatched operations survive caller disconnect. |
| [`schema.py`](../../phalanx/schema.py), [`testdb/schema.sql`](../../server/internal/testdb/schema.sql) | Python owns canonical SQLite initialization; Go tests have a checked DDL copy. Generated JSON columns, constraints, partial indexes, triggers and projection tables are behavior, not just table names. |
| [`sqlstore/writers.go`](../../server/internal/sqlstore/writers.go), [`results.go`](../../server/internal/application/results.go), [`lifecycle.go`](../../server/internal/application/lifecycle.go) | Capacity, one writer/attempt, expected versions, receipts and finalization depend on serialized writes. Finalization commits intent first, then uses a savepoint and durable retry; a replay retains the original response bytes even after completion. |
| [`background.go`](../../server/internal/application/background.go), [`refresh.go`](../../server/internal/application/refresh.go) | Existing loops process finalization and dependency refresh/audit, with batches of 32. Due jobs/cursors are durable. They must progress without incoming HTTP traffic. |
| [`sqlstore/operator.go`](../../server/internal/sqlstore/operator.go), [`captains.go`](../../server/internal/sqlstore/captains.go), [`flags.go`](../../server/internal/sqlstore/flags.go), [`scout.go`](../../server/internal/sqlstore/scout.go) | Shared queries retain explicit dialect fragments for JSON functions, scalar `max`, boolean aggregation, insertion-order precedence and dynamic operator filters. Replacing `?` with `$1` alone is insufficient. |
| [`server_admin.py`](../../phalanx/server_admin.py), [`store.py`](../../phalanx/store.py), [`deployment.py`](../../phalanx/deployment.py) | Python offline initialize/backup/restore currently operate only on SQLite. Go package selection and local supervisor ownership remain supported; clients/reconciler do not gain SQL access. |

The Go application remains the sole production state machine. Python remains
CLI/Captain/writer/reconciler, request-model/lifecycle vocabulary and explicit
offline administration. Do not resurrect the retired Python HTTP/domain server.

## Intended data flow and support policy

```mermaid
flowchart LR
    Clients["Local CLI / Captains / writers / reconciler"] -->|existing bearer HTTP contracts| API["Native Go API + same-origin Scribe"]
    API -->|selected at startup| SQLite[("Local SQLite file + OS ownership lock")]
    API -->|bounded SQL connections| PG[("Local PostgreSQL or future Cloud SQL PostgreSQL")]
    Admin["Explicit offline admin / migrator"] --> SQLite
    Admin --> PG
    Host["Execution host: Git, worktrees, native sessions, checks, private credentials"] --- Clients
```

For future hosting the same API image runs on Cloud Run and connects to Cloud
SQL. Execution hosts stay local; no Git credentials, worktrees, prepared checks,
native runtime sessions or runner cutover move into the service. Reports, drafts,
history, receipts, jobs, observations, usage, scout state and board projections
live in the selected database, never in container files or process-only queues.
Packaged static assets/binary are immutable; temporary files are disposable.
Object storage is not needed for this conversion's existing text/JSON records.

**Retain SQLite as a supported local backend**, defaulting to the current
`PHALANX_DB` behavior, schema26 and existing supervisor/OS-lock semantics.
PostgreSQL is the intended future hosted backend and a supported local development
mode after the recorded acceptance. Do not silently convert, auto-detect by trying connections, dual-write,
fall back to SQLite after a PostgreSQL failure, or place SQLite on a Cloud Run
filesystem/network mount. Both backends run the same Go application.

Configuration (storage selection is PG-03; explicit container mode is PG-05):

| Setting | Contract |
| --- | --- |
| `PHALANX_STORAGE=sqlite\|postgres` | Default `sqlite` for existing installs. Unknown values fail before listening. Selection is explicit and fixed for the process. |
| `PHALANX_DB` | Existing absolute SQLite path, required in SQLite mode. PostgreSQL mode rejects a simultaneously configured nonempty SQLite path, avoiding accidental wrong-store startup. |
| `PHALANX_POSTGRES_DSN` | Required only in PostgreSQL mode; one dedicated installation database with a fixed `phalanx` schema and controlled search path. Reject conflicting backend configuration. Never echo connection strings, SQL arguments or tokens in errors, health, version output or evidence. |
| `PHALANX_PG_MAX_CONNECTIONS` | Positive integer, default **8** total runtime physical connections per process, including health/background traffic; no second uncounted pool. Idle cap no larger than total. |
| `PHALANX_LISTEN_MODE=local\|container` | Default `local`, preserving current host/port requirements. Explicit container mode requires PostgreSQL, disables trusted-local board mode, binds `0.0.0.0` and uses validated `PORT` (default 8080). Reject contradictory bind arguments rather than silently ignoring them. |

Local PostgreSQL uses a disposable, loopback-published PostgreSQL 17 container
and generated local credentials; it requires no Google account, SDK, network
access to Google, or Cloud SQL connector. Pin the maintained image by digest in
the implementation and document refresh policy. Unix socket DSNs and
certificate-verified TCP connections must work; plaintext is an explicit
loopback-only development choice. Future Cloud SQL attachment/proxy/network and
credential selection belong to the hosting phase, not this plan's execution.

Connection sizing is a contract, not reliance on unlimited server connections:
`overlapping instances (including old revisions) * per-process cap + explicit
admin connections + operational reserve <= database connection budget`.
For a local two-instance test: `2 * 8 + 2 + 6 = 24`; the admin tool caps itself
at 2. This is a test budget, not a Cloud SQL tier, autoscaling limit or cost
commitment. A later host must bound rollout overlap as well as steady replicas.
Pool acquisition has a four-second upper bound and returns the existing
503/`Retry-After: 1` contention shape on exhaustion; `/health` is bounded too,
not an uncounted escape connection. Evidence must include physical connections.

## Storage boundary, schema and migration ownership

PG-01 implements `internal/storage` for record types, `Store.Read`/`Write`
transaction callbacks, typed `Tx` repository operations and storage errors.
`internal/sqlite` implements the contract without changing the existing
transaction engine. Its operation boundary translates record absence, driver
diagnostics and commit/savepoint outcomes before application callbacks inspect
them. The application validates operator filters and scopes cursors; SQLite
constructs matching SQL behind typed `OperatorFilter` parameters. No SQLite SQL
or driver error checks belong in the backend-neutral application/HTTP layer.
The Go application remains the single state machine; there is no ORM, generic
query-language framework, PostgreSQL driver or runtime backend selector in PG-01.

Use pgx's maintained `database/sql` adapter, pinned in Go modules, so the existing
SQL transaction style is reusable. Keep separate PostgreSQL SQL implementations
for dialect-specific queries. Do not force PostgreSQL into emulating SQLite
PRAGMAs or wrap every table in a new domain service.

PostgreSQL has its own versioned, checksummed SQL migration ledger; its first
schema describes schema26's logical data, not a claim that the dialects share a
physical version. Native Go admin subcommands own PostgreSQL initialization,
migration/version inspection and import. The existing Python `server` command
dispatches PostgreSQL admin to the explicitly selected verified Go executable;
it retains existing SQLite implementations and does not add a second Python
PostgreSQL/domain stack. No automatic migration at HTTP startup, on health, on
client discovery, or per Cloud Run instance. A future deployment runs one
explicit migrator before a compatible service revision; no deployment job is
created now.

Migrations take an exclusive database advisory transaction lock on a documented
schema-lock key. Runtime operations pin one physical pool connection, acquire
the shared session counterpart **before BEGIN**, then begin their transaction
and check compatibility. Hold the lock through transaction cleanup and unlock
on that same connection; discard the connection if cleanup is uncertain.
Connection loss aborts its transaction and releases its locks together. This
prevents a migration racing a transaction and makes an older binary refuse an
incompatible next transaction. Taking a transaction lock via SELECT after
beginning REPEATABLE READ would establish a possibly stale pre-wait snapshot;
do not use that ordering. Health follows the same schema-compatibility rule.
These locks use the existing bounded pool, not dedicated extra connections.
The write-admission lock below has a separate documented key.
Initialization refuses a nonempty,
foreign or partially initialized schema; migration refuses unknown versions,
checksum drift and concurrent exclusive ownership with visible diagnostics.
Rollback is a compatible binary on current data or a verified disposable restore,
not automatic destructive down-migrations. Runtime roles have DML/sequence
permissions only, migrator roles own DDL; do not require runtime superuser.

Port **every** schema object/seed, including dispatch/scout settings, dependency
audit, operator progress/change tokens/PR projection, immutable receipts and
historical title/removal evidence. Preserve FKs, partial uniqueness (one open
execution, attempt, writer and scout pass), status/final-output checks, and
transactional operator invalidation. Retain the current trigger effects using
PostgreSQL triggers or equivalent writes inside the same transaction, with
contract tests; no eventual cache is authoritative.

Identifiers and existing timestamp spelling stay stable; millisecond queue
times, nanosecond refresh ordering and counters use 64-bit integers. Replace
SQLite `rowid` tie-breaking with explicit insertion-order identities and import
the original per-table order, especially Captains, writers, actions and scout
passes. Sequences must be advanced after import. Generated stage/status/outcome
and JSON-null-versus-absent behavior require parity fixtures.

Do not normalize receipt response JSON through JSONB: store/replay its exact
UTF-8 bytes, preserve the original request digest and response, and keep historical
canonicalization in `internal/contract`. JSON documents may be stored as raw text
with validation; JSON query projections must not redefine canonical bytes.
PostgreSQL text/JSONB cannot represent every SQLite/user string (notably decoded
U+0000). The HTTP boundary now rejects decoded U+0000 in JSON keys and values
with 422 for both backends; a literal `\\u0000` remains valid. Migration 4 stores
JSON as exact text and uses native JSON projections instead of a byte parser.
Non-JSON byte fields and historical receipt bytes remain unchanged; migration
must fail transactionally rather than strip incompatible existing values.
Add fixtures for NUL rejection, literal escapes, Unicode,
large numbers, empty/null/absent values, equal timestamps and receipt whitespace.
The schema/query item must inventory type/collation/JSON/trigger differences
explicitly and prove they preserve observable behavior.

## Atomicity, concurrency and recovery

Choose the smallest correct first implementation: **serialize mutation
transactions across all PostgreSQL API instances with a database advisory
transaction lock**, not a process mutex, OS file lock or new distributed lease
service. This deliberately preserves today's single-writer semantics and
cross-item capacity/dependency invariants. Parallel read snapshots remain
possible. Higher write throughput/per-item lock sharding is later work backed
by measurements, not a hidden prerequisite or promise.

For PostgreSQL `Write`, acquire the schema shared lock as above, begin READ
COMMITTED and then take the global write lock **before any domain read**, so data read after
waiting reflects the preceding writer's commit. Keep a fixed lock order and
use transaction-local settings. Read operations use READ ONLY REPEATABLE READ
snapshots; a board page cannot combine different committed states. Keep
expected-version updates and unique constraints as independent fences.
Do not use READ COMMITTED for multi-query read snapshots or take a stale
REPEATABLE READ write snapshot before waiting for admission.

Atomic write scopes include receipt lookup/insert plus its mutation, intake and
dependencies, capacity settings/count/grant, writer registration/replacement,
claim/result/version/history, replies/steering/stop, observations/merge
enrichment, scout claim/complete and dependency scheduling. A duplicate receipt
loser must replay the winner or return the existing payload-mismatch conflict,
never partially apply work. Database isolation/locks are not permission to
change the writer/nonce/attempt or ready/draft/checked-in rules.

Use a two-second PostgreSQL lock timeout and bounded pool acquisition. Map
known rolled-back lock/deadlock/serialization failures to explicit retryable
contention, preserving original keys/fences. Do not automatically replay a
callback that has generated IDs or changed response state. Distinguish stale
version/domain conflicts from storage availability. A lost COMMIT acknowledgement
is **unknown**, never success or definitely rejected: discard the connection
and reconcile original receipt/current state before any original-key retry.
Logs redact DSNs and arguments. No provider or native-runtime calls occur in
transactions. Schema ownership, authorization and receipt bytes are hard gates;
historical throughput aspirations are not new acceptance thresholds.

Existing durable jobs remain in Go, in the same service, without a new broker,
scheduler or worker service. Multiple instances may discover the same due
batch; each finalization re-reads the job and execution inside serialized Write
before applying effects. Preserve intent commit, digest/revision checks,
savepoint rollback, failure counters/backoff/stalled-owner retry and exactly
one terminal output. Dependency refresh commits cursor/effects together and
revalidates eligibility at actual claim. Startup audits must be idempotent and
must not continually reset a peer's progress. Kill/restart resumes persisted
intent/jobs; replaying a stored response must not re-run phase two.

The future hosting profile therefore requires **instance-based CPU allocation
and at least one minimum instance** for background progress while idle.
Request-only CPU/scale-to-zero is not a supported liveness configuration for
these loops. Database correctness must still survive multiple/replaced instances
and arbitrary termination. This may conflict with the eventual hosting budget:
later hosting must price this honestly or seek an explicit different
background architecture, not silently rely on request traffic to finish work.

## Process lifecycle, HTTP and client/admin boundaries

Preserve routes, auth roles/scopes, same-origin/browser checks, statuses, error
envelopes, receipt digests/bytes, timestamps, Scribe paging/ETags and Python client
behavior. Container/proxy loopback is not trusted-local browser authority:
`PHALANX_LOCAL_BOARD=1` must fail in container mode; spoofed Host, forwarded
headers and origins must not authorize tokenless writes. Use the existing
configurable HTTPS base URL and stored bearer credentials; do not add OAuth,
IAM-only client access, CORS or multi-user/workspace redesign.

PostgreSQL runtime does not acquire a local database-adjacent OS lock.
SQLite keeps it. Container startup checks DB connectivity/version/assets
before readiness, never initializes/migrates; `/health` retains its existing
public response shape and database check. A separate minimal liveness probe
may be added only if needed without weakening readiness. Keep revision/schema
identity credential-free and distinguish backend physical schema versions.

Container mode must handle SIGTERM as PID 1: stop new HTTP/job admission, drain
accepted work for **at most 8 seconds**, cancel remaining service-owned operation
contexts, close pools and exit within Cloud Run's 10-second termination window.
Caller disconnect remains distinct from service shutdown. SQLite/local mode
keeps its existing unbounded graceful drain unless explicitly opted into a new
documented profile. Do not merely add a timeout to `Shutdown` while detached
database callbacks continue forever. PostgreSQL container transactions also
need bounded statements (5 seconds) and transaction lifetime (6 seconds);
cancelled pre-commit work rolls back, interrupted COMMIT remains unknown.
Long offline migration/import/backup uses separate explicit admin limits.
Persisted intent/receipts, not a successful HTTP response, define acceptance.
Crash recovery must also work when no graceful shutdown occurs.

Package a non-root Linux/amd64 image containing the Go executable, CA
certificates and Scribe assets, no Python API or runtime credentials. Read-only
container root must be sufficient. Local compose starts only isolated PostgreSQL,
the explicit migrator and the API with a named disposable volume; do not mount a
real muster, discover host tokens, or reuse an occupied port. Document PowerShell
and POSIX clean-start, health/authenticated intake, down/up with volume retained,
and explicit disposable-volume cleanup. Existing Windows/macOS/Linux CLI and
SQLite paths remain supported.

Python clients, Captains, writers and reconciler continue HTTP-only operation.
The [PG-05 workflow](../../server/containers/README.md) implements the opt-in
listener/deadlines, pinned read-only scratch image, explicit Compose migrator
and private disposable PowerShell/POSIX harness. Its required Ubuntu container
job retains real termination/idle/replacement measurements; local emulation is
not Cloud Run/Cloud SQL validation and changes no existing service.
Offline `server initialize|backup|restore` selects the backend explicitly;
PostgreSQL backup/restore wraps compatible `pg_dump`/`pg_restore` tooling with
exit-code checks, sanitized diagnostics and restrictive artifacts. Initialization
and restore refuse existing/nonempty destinations. Backup must use a consistent
snapshot; never shell-interpolate a DSN. No network backup or production
database access is authorized by implementation tests.

## Disposable import and rollback rehearsal

Conversion is an explicit **offline** SQLite-to-PostgreSQL import, not an
in-place schema rewrite, live replication or a production cutover:

1. Generate a synthetic schema26 SQLite installation with open and terminal
   work, writers/attempts/capacity, questions/replies, all receipt scopes, reports,
   observations, flags, usage, scouting, titles and removal/archive evidence.
   Hold its service lock and validate application identity, integrity and FKs.
   Take a consistent snapshot; source/live clients are never mutated.
2. Import into a new disposable PostgreSQL target under exclusive admin/schema
   ownership, refusing nonempty or incompatible targets. Enumerate every source
   table/object; silently skipping unknown tables/columns is forbidden. Load in
   FK-safe order with constraints enabled or validated before success, preserving
   IDs, links, raw payload bytes, timestamps and insertion-order semantics.
   Suppress/rebuild only derived projections deterministically; preserve
   original operator progress and historical counters.
3. Emit a credential-free manifest: source identity/version/fingerprint, target
   migration version, tool/source revision, table counts, ordered logical content
   digests and per-table discrepancies. Compare authoritative rows and decoded
   values, not counts alone. Verify constraints, projection parity, receipt byte
   replays, sequence heads and current HTTP/client behavior before success.
4. Inject a halfway failure; destination is rolled back or visibly marked
   incomplete and unusable by HTTP. Never silently resume against partial data.
   A retry either uses a clean destination or matches a completed import receipt
   for that exact immutable source; a different source fails visibly.
5. On disposable PostgreSQL, advance work, backup and restore to a fresh DB and
   demonstrate the restored current state resumes. Separately return the local
   harness to the untouched source SQLite and prove its digest/behavior unchanged.
   That source represents **pre-conversion state only**: it cannot roll back
   PostgreSQL writes. No reverse importer or cross-backend post-cutover rollback
   is claimed. A later real cutover needs its own freeze, backup, compatibility,
   recovery/data-loss decision and service-owner authorization.

## Execution graph and intake

All seven items are ready PR work targeted to **`checked_in` on `main`**.
Every dependency below means the prerequisite's actual verified `checked_in`
milestone, never merely publication. Each item must add focused tests with its
implementation; PG-06/07 extend them, not postpone correctness until the end.
Normal repository CI/protections and applicable independent final-head review
remain binding. Current planning-writer authority records charter revision
`1ad72eba79c0c0498faa5dda1b2f956e38dd7fc7e807d80e939e8469de10fae4`,
`independent_final_head_review=required`; each later writer reads current
authority rather than treating this historical projection as approval.

| Key | Concrete deliverable / completion milestone | Requires |
| --- | --- | --- |
| PG-01 | Backend-neutral typed transaction/storage boundary; unchanged Go+SQLite HTTP behavior and existing tests. No PostgreSQL feature enabled. | Plan item `46c6ea6414164f1582ab1be0229aa2a0` |
| PG-02 | PostgreSQL 17 schema, lossless field/order map, migration ledger and explicit native admin initialize/migrate/version with locking/refusal tests. Runtime selection remains disabled until PG-03. | Plan item `46c6ea6414164f1582ab1be0229aa2a0` |
| PG-03 | Complete PostgreSQL query adapter wired to Go HTTP, bounded pools, cross-instance serialized mutations, snapshot reads, fences, receipts and restart-safe finalization/refresh/scout behavior. | **Both PG-01 and PG-02 checked_in** |
| PG-04 | Python offline-admin dispatch, safe synthetic SQLite importer/verifier and PostgreSQL backup/restore; disposable integrity/failure/rollback rehearsal. | PG-03 |
| PG-05 | Explicit container listen/shutdown profile, packaged image and local clean-start compose/instructions, preserving local SQLite/auth behavior. | PG-03 |
| PG-06 | Real PostgreSQL multi-process concurrency/fault/restart/HTTP-client suite in required CI; preserved SQLite and supported-client OS coverage. | PG-03 |
| PG-07 | Integrated clean-machine/container/client/import/current-data recovery acceptance and persisted evidence on the integrated revision; fixes delivered before closure. | PG-04, PG-05, PG-06 |

**Amendment 2 (owner-approved, 2026-12-02 UTC):** PG-01 and PG-02 execute in
parallel after the completed plan. Schema/admin must not depend on unmerged
storage-boundary code, duplicate the application state machine or select
PostgreSQL HTTP prematurely. PG-03 joins **both actual checked_in milestones**,
not publication or ready state. PG-04/05/06 may execute in parallel after PG-03
merges; their PG-07 join is unchanged. This supersedes the original PG-01 ->
PG-02 -> PG-03 sequence without recreating already-admitted work.

The [schema/admin mapping and command reference](../../server/internal/postgres/README.md)
records PG-02's physical migration 1, all schema26 field/object/order mappings,
lossless byte storage, advisory-lock key/order and least-privilege roles.
PG-03 appends migration 2 for lossless ASCII search, implements all typed queries
and uses schema key `0x50484c5800000001` before BEGIN plus global write key
`0x50484c5800000002` before domain reads. Its targeted real-PostgreSQL,
two-process HTTP and Python-client acceptance is described in that reference;
PG-06/07 extend it, not replace these correctness checks.
Its standalone native administration executable does not start HTTP; packaging/
verified Python dispatch remains PG-04's responsibility.

This is one coherent
conversion sequence, not one implementation PR and not a new Phalanx scheduler.
The [JSON manifest](postgresql-work-items.json) preserves the original intake
bodies/keys as historical records and carries versioned amendments/current
prerequisites. Its logical keys are local references, **not** server-assigned IDs.
Already-admitted items use version-fenced steering/dependency amendments and
their original receipts/identities; **never re-POST** an edited body under an
original idempotency key or create replacement items to apply this graph.

Original authenticated coordinator intake procedure (historical for already
admitted items; do not repeat it to apply Amendment 2):

1. Persist this plan/manifest revision and find existing items/receipts for
   label `postgresql-conversion`; do not create duplicate executions on retry.
2. Walk manifest order. Resolve each `prerequisites` entry to its literal
   `item_id` or the previously returned ID for `logical_key`. Set
   `intake.dependencies` to exactly those `{upstream_id, milestone}` pairs;
   never send logical keys as item IDs or send the wrapper as the HTTP body.
3. Submit the resulting `intake` to ordinary owner-authenticated `POST /v1/items`
   with the entry's stable `idempotency_key`. Keep the resolved request/receipt
   mapping outside credentials; an uncertain reply reuses that exact request/key.
   Do not mutate it to fit edited scope: use ordinary steering/new revision
   through the coordinator. No runner/scoped-writer intake or raw queue SQL.
4. Return the actual logical-key-to-ID mapping and enqueue all items, even those
   whose dependencies have not passed. PG-01 and PG-02 wait for this plan's merge;
   PG-03 waits for both checked_in results under Amendment 2.
   Captain pickup/reconciliation releases dependencies normally. Continue through
   PG-07 without asking the owner to reauthorize routine execution.

## Required evidence and final acceptance

PG-06 exercises the real PostgreSQL adapter and **two independent Go processes**,
not mocks or SQLite-only tests: race same-key intake and mismatched payloads;
race two Captain registrations/claims and global capacity changes at limits;
stale nonce/writer/attempt/version/result and owner replies; Building-release/
handoff versus stale GitHub observations; duplicate scout completion; concurrent
report finalization and dependency refresh. Assert exactly one open writer and
attempt, no capacity overgrant, no missing/duplicate history/output and correct
dependency milestones. Repeat controlled races at least 20 times with barriers
and assertions, not probabilistic sleeps.

Kill a process before commit, after commit before response, between intent and
finalization, during savepoint failure/backoff and mid-refresh batch; restart
both/either against the same DB. Include PostgreSQL restart/connection loss,
COMMIT-acknowledgement loss, lock timeout, deadlock/serialization classification,
pool saturation/leak recovery, idle background progress, Unicode/NUL and receipt
byte replay. Confirm original-key reconciliation and no resurrection of ended
writers. Record exact test IDs, counts, versions, seed/fault points and outcomes.
Use bounded waits and clean up only harness-owned processes/data.

PG-07's [persisted matrix](../pilots/postgresql-local.md) records the integrated
revision, executed commands and actual environments. Its acceptance contract follows:
PG-07 runs the integrated merged revision and records commands, versions,
image/source SHA, manifest/digests, connection maxima, shutdown timing,
test-set identity and pass/fail for every criterion. Run both a clean SQLite
local start and a clean PostgreSQL container start; drive actual unchanged
Python CLI/Captain/writer/reconciler HTTP clients, Scribe/auth rejection cases,
and isolated end-to-end report plus simulated observed PR delivery. No real
runner/session/service cutover is required. Repeat import/backup/restore/restart
on the integrated binaries; distinguish preserving post-import PostgreSQL
writes from merely reopening pre-import SQLite. Missing prerequisites are a
visible blocker, not a fabricated success. PostgreSQL becomes documented
supported local operation only after this acceptance passes.

**Excluded throughout:** hosting/provisioning, cloud resources, billing changes,
DNS/exposure, credentials/IAM, production data access/copy/migration, live
service changes and runner cutover. Operator-specific hosting details remain
outside this public plan and are not configuration defaults or authorization.

**Evidence ceiling:** local PostgreSQL/container tests establish cloud-compatible
software behavior, not a deployed Cloud Run/Cloud SQL result, IAM/network/TLS
configuration, cost, backups/SLO or successful real client cutover. Actual
deployment testing is deferred to PH-20/a separately authorized hosting item.
The owner returns to hosting after PG-07; do not conflate source merge, local
acceptance and live adoption.

### External runtime references

Reviewed 2026-12-02; hosting must recheck the then-current contracts:

- [Cloud Run container contract](https://docs.cloud.google.com/run/docs/container-contract):
  Linux/amd64, `0.0.0.0:$PORT`, non-durable filesystem, SIGTERM followed by
  SIGKILL after 10 seconds.
- [Cloud Run billing/CPU allocation](https://docs.cloud.google.com/run/docs/configuring/billing-settings):
  instance-based CPU is required here for idle background work; it does not
  remove the need for durable restart recovery or minimum-instance planning.

## PG-04 offline administration and executable rehearsal

This is **synthetic disposable local evidence only**, based on integrated PG-03
`8538f087554154d678e33432fbfa7dbfed127776`. It is not a production conversion,
reverse migration, service restart, runner cutover or hosting authorization.
The exact final candidate/tool identities and command results accompany the
PG-04 delivery evidence; build/test reruns must identify their actual source
head rather than attributing dirty binaries to an earlier clean revision.

Python `server initialize|backup|restore|import-sqlite` selects `--storage`,
then `PHALANX_STORAGE`, then the preserved SQLite default. PostgreSQL requires
`PHALANX_POSTGRES_DSN` and rejects `PHALANX_DB`; SQLite rejects contradictory
PostgreSQL connection/tool flags. Python does not open PostgreSQL or implement
another store/domain stack. It verifies the selected native admin's independently
reviewed SHA-256, probes its credential-free `--build-info` for a pinned commit
and logical schema26, and delegates without a shell or fallback. Select the
admin executable with `--go-binary`/`--go-sha256`, or
`PHALANX_POSTGRES_ADMIN`/`PHALANX_POSTGRES_ADMIN_SHA256`.

Build and verify a clean reviewed revision before use:

```powershell
$head = git rev-parse HEAD
go -C server build -trimpath -buildvcs=false -ldflags "-X main.revision=$head" -o C:\private\phalanx-postgres.exe ./cmd/phalanx-postgres
if ($LASTEXITCODE -ne 0) { throw "Admin build failed" }
# Compare against independently retained reviewed build/hash evidence.
Get-FileHash C:\private\phalanx-postgres.exe -Algorithm SHA256
$env:PHALANX_POSTGRES_ADMIN = "C:\private\phalanx-postgres.exe"
$env:PHALANX_POSTGRES_ADMIN_SHA256 = "<verified lowercase SHA-256>"
$env:PHALANX_STORAGE = "postgres"
Remove-Item Env:\PHALANX_DB -ErrorAction SilentlyContinue
# Set PHALANX_POSTGRES_DSN privately for the NEW disposable target, never in argv/logs.
python -m phalanx server import-sqlite C:\synthetic\source.sqlite3
if ($LASTEXITCODE -ne 0) { throw "Import failed; inspect sanitized verification output" }
```

Do **not** initialize an import target first. The importer acquires the original
SQLite `.service.lock`, opens `mode=ro`, and retains one consistent read
transaction through target verification/commit. It validates application ID,
schema26, `integrity_check`, `foreign_key_check`, and the exact canonical
`sqlite_schema` DDL/index/trigger fingerprint
`0dcb83756493575e32e7c2daa6aa08bdcf3ec05373a8bb488b07578a1a27e507`.
Unknown DDL, even with a schema26 pragma, is refused rather than guessed.

The target must be a dedicated empty compatible PostgreSQL 17 database with
no other connected services. Exclusive schema ownership encloses initialization,
all 30 logical tables and generated-column verification, deferred-then-validated
FKs, sequence heads and the completed receipt in **one transaction**. CHECK,
outcome and collision-safe uniqueness triggers remain active. Only derived
side effects are suspended while copying. Every named column is inventoried;
all source rowids (including gaps) become explicit insertion identities.
Authoritative raw UTF-8 bytes, nulls, timestamps, reports, request digests,
receipt response whitespace and historical progress/revision counters survive.
The real PR projection trigger is exercised under a savepoint and its full
result compared before retaining the verified historical source rowids.
Derived numeric/Boolean projection spellings compare by their SQLite logical
values; raw authoritative JSON is never normalized.

The sanitized manifest includes source schema/content fingerprints, tool commit,
exact target migration checksums, and both source/target row counts and
length-framed deterministic SHA-256 logical digests for every table, including
generated columns and insertion order. It contains no paths, DSNs, tokens,
installation identity or row contents. Failure exits nonzero with
`verified:false` and available digests/discrepancies. Only successful verification
stores `verified:true` in the single immutable-by-application import receipt.
Appended migration `003_import_receipt.sql` makes the physical ledger version
**3**; released migrations 001/002 are unchanged. Runtime roles must not receive
receipt/ledger mutation privileges.

An interrupted import rolls back the entire schema/data/receipt. A subsequent
attempt refuses foreign/partial/nonempty targets, or replays the original
completed receipt **only for exactly the same unchanged source fingerprint**.
A changed source cannot inherit earlier success. Unknown COMMIT is not success:
retry the identical source to reconcile its receipt before taking another action.

For current-data recovery, first stop only the **owned disposable** HTTP
processes and close their PostgreSQL connections. Select reviewed PostgreSQL
17 tools explicitly; the native admin checks `pg_dump`/`pg_restore --version`,
uses argument arrays and isolated libpq environment fields, and never puts a
DSN/password in argv or echoes server diagnostics:

```powershell
$env:PHALANX_PG_BIN = "C:\reviewed-postgresql17\bin"
python -m phalanx server backup C:\synthetic\new-backup-directory
if ($LASTEXITCODE -ne 0) { throw "Backup failed" }
# Privately select another NEW EMPTY disposable PostgreSQL database.
python -m phalanx server restore C:\synthetic\new-backup-directory
if ($LASTEXITCODE -ne 0) { throw "Restore failed; target remains fenced" }
```

Backup holds offline schema exclusion and exports its consistent snapshot to
`pg_dump`. Its new directory/files are owner-only (0700/0600 on Unix; protected
owner DACL on Windows). The custom archive and manifest cover every PostgreSQL
table and exact sequence head/called state, including migration/import receipts
and physical uniqueness metadata.
Restore checks archive checksum, backup format, PostgreSQL major and exact
migration set before touching a new target. `pg_restore --single-transaction
--exit-on-error --no-owner --no-acl` loads it; a separately committed
`public.phalanx_restore_fence` blocks runtime admission until the native tool
revalidates the ledger and every table's full logical digest. Tool/verification
failure or interruption retains that fence. Never clear it manually; use a new
destination. A backup checksum is not authenticity: restore only trusted
artifacts with independently retained provenance/hash evidence.

### Reproducible test identities and rollback boundary

Use CPython 3.14, Go 1.27.4 and reviewed PostgreSQL **17.12** with fsync on,
an owned loopback-only disposable cluster and newly generated local credentials.
Set `PHALANX_TEST_POSTGRES_DSN` privately to that cluster's test-control database
(needs disposable CREATEDB/CREATEROLE), `PHALANX_PG_BIN`,
`PHALANX_TEST_PSQL`, `PHALANX_TEST_POSTGRES_ADMIN` and `PHALANX_TEST_SERVER`
to the reviewed tools/binaries, and `PHALANX_REQUIRE_POSTGRES_TESTS=1`.
No missing prerequisite may silently skip a required rehearsal.

```powershell
go -C server test -count=1 ./internal/postgres ./cmd/phalanx-postgres ./cmd/phalanx-server
python -m unittest discover -s tests -p test_server_admin.py
python -m unittest discover -s tests -p test_postgres_admin.py
python -m unittest discover -s tests -p test_postgres_http.py
```

`TestSQLiteImportAtomicReplayAndCurrentDataBackup` populates **all 30 tables**:
open/terminal executions, active/ended writers/attempts/Captains, capacity,
history/questions/replies, reports/drafts/finalization, dependencies/cursors,
every receipt-scope family, observations/checks, flags, usage/scouting, title
clearing and removal/archive evidence. It includes NUL/Unicode, SQL/JSON null,
raw numeric/whitespace spelling, int64 counters, sparse rowids and equal times.
It injects mid-import failure, checks whole-schema rollback, exact-source replay,
changed-source refusal and unchanged original SQLite bytes; later PostgreSQL
runtime writes, sequences and receipts survive backup/restore and restart.
`TestImportSourceExclusionAndValidation`,
`TestImportRefusesNonemptyLiveAndInconsistentProjection` and
`TestRestoreFailureFencesAndBackupVersionRefusal` cover source locks/FK/schema
drift, live/nonempty targets, inconsistent projections, incompatible archives,
tool failure, digest mismatch, runtime fencing and refusing partial retries.

`PostgresOfflineAdminTest.test_http_receipts_original_sqlite_and_evolved_postgres_restore`
drives unchanged Python HTTP clients and real Go processes. Original SQLite and
imported PostgreSQL agree on health, repository/item/history/capacity and board
projections (only wall-clock elapsed-age fields are excluded), with **exact raw
intake, question/reply and draft-result receipt replay**. It then completes and
stores the report on PostgreSQL, backs up/restores to another new database and
verifies those later writes and receipts through restarted HTTP. Separately it
checks the original SQLite digest and reopens that original file: the pre-import
review/receipt behavior remains, and the later PostgreSQL report is correctly
absent. **Old SQLite cannot roll back later PostgreSQL writes.** Neither this
rehearsal nor its source merge claims reverse migration or production cutover.
