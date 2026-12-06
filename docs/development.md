# Develop Phalanx

## Run the tests

Build `server/cmd/phalanx-server` with the prepared Go environment, outside the checkout,
and set `PHALANX_TEST_SERVER` to that absolute binary path. Copy `phalanx/static` to its
sibling `assets` directory for deployment/package tests. Run localhost HTTP and persistence
tests with `python -m unittest discover -s tests -v`. Before opening or updating a PR,
run only the modules that cover the change, as [AGENTS.md](../AGENTS.md) describes.
Test modules import sibling fixtures, so use discovery with `-p test_intake.py`, not
`python -m unittest tests.test_intake`. Tests use standard-library unittest and locked
Python client/admin dependencies. Git fixtures set their own identity and use
`--git-dir`, requiring no global Git configuration.

### CI shards

The [CI workflow](../.github/workflows/ci.yml) runs the full unit suite with locked
dependencies on every pull request and push to `main`: Windows/Python 3.12 (three
shards), Linux/Python 3.14 (two), and macOS/Python 3.14 (two). Each shard builds
the native Go HTTP fixture. One standalone envelope probe also uses the real Go
executable. The platform and envelope jobs use one shared setup action and build
the server once, reusing that executable for their checks; jobs that do not use it
(Unix foundation, container lifecycle, PostgreSQL acceptance, which builds its own)
skip that build. The workflow declares the pinned Go environment once. Native Go foundation checks run on all three
platforms, with one Go test invocation per job (including `-race` on Unix).
The separate runtime-safety job exercises Windows packaging and isolated Task
Scheduler ownership. It compares its build with the Windows foundation artifact
to retain the reproducibility proof without rebuilding either executable.
The required `Tests` aggregate passes only when all seven Python shards, the probe,
all three foundation jobs, the Windows runtime-safety job, the container-lifecycle
job and the PostgreSQL 17 concurrency/recovery job pass. PostgreSQL acceptance owns an isolated cluster,
keeps production durability settings, and fails explicitly for missing tools,
wrong major version, empty suites or skipped required tests.
The Ubuntu job configures the official signed PGDG package repository and verifies
its published key fingerprint; package installation does not create a system cluster.

### Real PostgreSQL concurrency and recovery

`python tests/postgres_acceptance.py --pg-bin <PostgreSQL-17-bin> --output <new-evidence-directory>`
builds the production Go HTTP/admin binaries, initializes a generated-credential,
loopback-only 24-connection cluster, runs native PostgreSQL tests and two-process HTTP acceptance,
then stops only its own cluster and removes its temporary data. Never supply a live
DSN or use production data. The harness selects its own unused port; PostgreSQL 17
tools, the prepared Go toolchain and the normal client dependencies are prerequisites.
For a prepared command prefix, repeat `--go-command` for each argv element (use
`--go-command=-File` for an argument starting with a dash).

`postgres-proof` CI artifacts retain source/binary identity, actual Go/PostgreSQL
versions, exact native/HTTP test IDs/counts, fixed race seed, executed commands and
outcomes. Native tests include lossless schema/query parity, real SQLSTATE
serialization/deadlock/lock-timeout classification and bounded pool recovery.
HTTP tests drain/restart both processes between report generations, assert no
background-write sources before each SQL barrier, and repeat receipt, claim, replacement, result and
last-slot capacity races 20 times, exercise owner/rework/handoff/scout/ETag fences,
and kill/restart real processes at SQL-observed transaction/finalization/refresh
barriers. A loopback PostgreSQL wire proxy drops an actual receipt transaction's
COMMIT acknowledgement; the request must report unknown and reconcile with its
original key. PostgreSQL itself is restarted on the same evolved database.
Finalization/refresh progress is observed through SQL with no incoming HTTP traffic.
Local acceptance extends this set with unchanged CLI/Captain/scoped-work/reconciler flows,
source/tool identities and persistent import/backup manifests. The
[acceptance matrix](pilots/postgresql-local.md) distinguishes local Windows,
Linux-container CI and deferred hosting. Missing required tools/tests never pass.

`python tests/shard.py INDEX COUNT` discovers the full suite, sorts by test ID, and
assigns tests round-robin using a one-based shard index. Every test, including new
tests and discovery failures, belongs to exactly one shard; no timing profile needs
maintenance. Each shard runs in test-ID order and fails if it selects no tests.

CI logs all test durations. Compare actual slowest/fastest Windows shard runtimes
over three consecutive runs and end-to-end workflow wall time against the baseline
when changing sharding or shared fixtures; the balance target is at most 1.3x.
Keep platform coverage, the standalone envelope probe, and the required `Tests`
aggregate intact.

### Shared fixtures

HTTP tests use the actual native Go production executable on isolated loopback sockets,
so urllib and unchanged CLI subprocesses exercise HTTP, authentication and background
tasks. Fixtures create synthetic stores with retained offline schema helpers; Go never
initializes a missing store. Every start owns a separate process group and stops/drains
that exact process before cleanup. Restart tests reuse the same evolved database.
`SharedServerFixture` keeps one Go process per class and restores a pristine SQLite
snapshot in place before each test, including schema changes. Keeping the same file
preserves the server's pooled connections. Tests that exercise process restart or
different startup settings still restart explicitly; standalone lifecycle fixtures
use `ServerFixture`. Shared class cleanup drains every owned process before removing
its database. Git workspace tests copy an immutable class-scoped repository into each
test's temporary directory rather than initializing and committing it repeatedly.
Shared Git and HTTP fixtures live in `tests/test_bootstrap.py`. Register temporary
directories with `self.enterContext(TemporaryDirectory())` before starting a server
so fixture cleanup stops the server before deleting its database.
`ServerFixture.request(..., raw=True)` retains response bytes for exact receipt/report
comparisons; `url` selects a specific process without changing fixture state.
`tests/postgres_fixture.py` owns disposable PostgreSQL database setup/cleanup and SQL,
and `tests/writer_fixture.py` shares writer registration and result submission.

CLI behavior tests use `tests/cli_runner.py` to call the real entry point in process,
capturing stdout, stderr and the exit code while restoring arguments, environment and
working directory after each call. The isolated deployment lifecycle test retains
`python -m phalanx` subprocess coverage for startup, restart and exclusive ownership.

`ServerFixture` does not accept Python apps or custom HTTP routes. Native internal
admission faults live in Go tests; production HTTP contention uses real external SQLite
locks and unchanged refusal/replay assertions. Python offline fixture/store unit tests
retain their own explicit short fault seams, not claimed Go coverage. The standalone
envelope probe also launches the real Go executable.
Offline Python storage uses SQLite's busy timeout without an in-process admission
gate. `test_store.SchemaTest` compares every initialized SQLite schema object and
identity/version pragma against `server/internal/testdb/schema.sql`; changing either
DDL copy without the other fails the suite.
Operator tests seed only the rows they need, keeping the large keyset-paging dataset
in the deep-paging case.

`tests/operator-create-fixture.html` exercises the real shell/client with mocked transport,
including owner connections (`?owner`) and tokenless local mode. The board, routes and
create browser fixtures run headless on the Windows CI runner through
`python tests/browser_fixtures.py` (standard library plus a local Chrome, Chromium or
Edge; `PHALANX_CHROME` overrides discovery); pass fixture file names to run a subset.
Their layout checks assume Windows (Segoe UI) font metrics. The production Go
route/asset flows are covered by `test_operator_web.py` and native Scribe tests
on disposable loopback stores. There is no Python fixture mount or production
`/fixtures` route. Never run fixture writes on a production muster; no browser
visual/layout recertification is inferred from HTTP tests.

The public landing page at `/` (`phalanx/static/landing.*`) only links to `/operator/`.
Its script checks for a remembered owner token or a Google session via
`/operator/auth/session` and only relabels the sign-in button; it never sends either.
Its demo clips under `phalanx/static/landing/` are recorded from the real board code
with fictional data by `python scripts/landing-demo/record.py` (headless Chrome encodes
WebM and MP4; no ffmpeg), which also writes WebP posters and WebVTT captions.
`python scripts/landing-demo/record.py og` renders the social card. Re-record when the
board UI changes noticeably, and keep demo data fictional.

## Route permissions and transactions

### Native Go server

The supported HTTP default lives in `server`: `internal/httpapi` owns route/auth/
transport projection, `internal/contract` validates presence/defaults and canonical
receipt bytes, `internal/application` owns atomic domain operations and durable
finalization/refresh jobs, `internal/storage` defines typed records, transaction
callbacks/operations and storage errors, and `internal/sqlite` implements that
contract with schema26 SQL, admission/connections/transactions and driver-error
translation. Application/HTTP code must not import SQLite or `database/sql`;
tests may use SQLite to construct disposable fixtures. Keep dialect-specific
operator matching in storage behind `storage.OperatorFilter`; validation,
cursor scoping and lifecycle decisions stay in the application. SQLite is the
default local backend; explicit PostgreSQL 17 shares these application contracts.
Neither tested backend selection nor a source merge changes a running service.
Reuse their existing helpers; do not put network/provider/native-session work inside
transactions or reimplement domain rules in clients. Accepted operations outlive HTTP
disconnect; explicit interruption rolls back and unknown commit outcomes require
receipt reconciliation. The shared OS lock covers HTTP and background-work drain.
Transaction callbacks are never automatically replayed. A `storage.ErrNotFound`
is record absence, `storage.Failure` retains backend diagnostics and contention
classification, and `storage.UnknownCommit` requires reconciliation. Successful
savepoint rollback returns `storage.FinalizationFailure`, allowing the existing
application finalization retry decision to persist in the enclosing transaction.
Writer admission is FIFO, with the existing reader batch between writers and
unchanged four-second admission bound. Cancelling the last waiting writer releases
queued readers without inventing a completed write or retaining phantom admission.

Use the prepared checks prefix from `server` for `go mod verify`, `go build -trimpath
-buildvcs=false ./...`, `go vet ./...` and `go test ./...` (`-race` on Unix). The native Go CI job needs
no Python oracle or generated source manifest. Test schemas are initialized in one
transaction without disabling foreign keys, production synchronization or admission.
Native JSON test logs preserve exact test IDs and per-test durations.

The separate required runtime-safety job retains [verified Go package regressions](go-server-release.md)
and isolated Windows Task Scheduler supervision. `server/release.py` verifies package
bytes/identity and reuses maintained Go-backed bootstrap/deployment/contract/Scribe tests.
Cross-platform native tests cover OS locks and production header boundaries; Unix
race checks and the complete Python client/admin suite remain required CI.

Native replacement coverage is maintained in executable Go tests, not only an inventory:

| Contract | Go regression |
| --- | --- |
| Roles and origin refusals | `httpapi.TestRouteRoleMatrix`, `TestRouteAuthorityWireBytes`, `TestRetainedDashboardPeerAndOriginVectors` |
| 422 field highlighting, exact idempotent replay and history | `httpapi.TestNativeValidationDetailsAndIntakeReplay`, `TestHistoryAndTimelineScopeAndMissing` |
| Inbox keyset and filter-bound cursors | `httpapi.TestNativeInboxKeysetAndOperatorCursorScope`, `application.TestFilteredOperatorPageContinuesAfterExactCandidateWindow` |
| Captains and archives | `application.TestCaptainLivenessBoundariesAgreeAcrossViews`, `TestArchiveStatusRetainsReplacementAndCaptainBlockers` |
| Reconciliation and transactional delivery/replay | `application.TestObservationAndDeliveryRollbackTogetherThenReplay`, `TestObservationStoragePreservesCanonicalPayload` |
| Scribe asset bytes, CSP, conditional reads, ranges and traversal | `httpapi.TestScribeAssetsServeRepositoryBytesAndSafeBoundaries` |

`tests/test_deployment.py` covers saved/explicit Go binary paths, missing-package
refusal, unmodified configuration and actual Go single ownership. `tests/test_server_admin.py`
covers exclusive new-store initialization without launching HTTP or overwriting data.

### Python offline administration

Follow [AGENTS.md](../AGENTS.md) and decision 67 before adding schema changes; do not
add migrations or compatibility machinery without authorization. `store.initialize`
creates the canonical SQL in `phalanx.schema` transactionally on an empty database.
An existing database must have the current application ID and schema version (26);
startup never replays schema history or rewrites records.

### Existing-store conversion

The service owner, not a writer or startup hook, owns activation. Do not run this
against live state or reset a queue. Rehearse on an operator-supplied snapshot first:

1. The service owner retains a reviewed supported-source snapshot at an explicitly documented
   archive path, makes it read-only, and retains its source revision as the rollback/archive
   pair. Supported schema-24 sources carry retired NOT NULL attempt lease columns;
   schema-25 sources have already removed them.
   Take that backup with the pinned deployed schema-24 environment and the explicit
   existing `PHALANX_DB`: `python -P -m phalanx server backup <snapshot>`.
   Do not use the target schema-26 admin command to open a schema-24/25 source.
2. From the reviewed target checkout, use the configured checks interpreter to run
   `python -m scripts.convert_store <snapshot> <new-database>`. Both paths must be
   operator-selected; the destination must not exist. This explicit offline converter uses
   SQLite backup for a consistent input, builds the canonical schema, disables triggers
   only while copying, and copies every retained table/column without changing values.
   It rejects unexpected tables/columns and never writes to the source.
3. Keep the JSON result with the owner-controlled archive. It identifies the source's
   absolute path/file SHA-256 and every source table's stored columns, row count and
   SHA-256 (ordered rows encoded as compact ASCII JSON arrays with a newline; blobs
   encoded as `{"blob_hex":"..."}`). Source changes during conversion abort publication.
   It also verifies row counts, typed-value hashes, bidirectional value comparison,
   foreign keys, integrity, and equality of `(type, name, tbl_name, sql)` from
   `sqlite_master` against a fresh database. `rootpage` is physical allocation, not
   schema, and naturally differs with data volume. Attempts, history, reports, active
   writer bindings, versions, timestamps, capacity and board caches remain intact.
   Retired attempt fields, `attempt_workers` and `external_rechecks` remain available in the retained source
   archive, not runtime tables.
   The reviewed converter now covers **24 -> 26 directly**, including the retained-column
   conversion formerly used for 24 -> 25, or **25 -> 26** if that prior conversion was already
   activated. Both initialize only the four new scouting tables, with scouting disabled;
   the source inventory must otherwise match exactly. There is no need to run an obsolete
   intermediate service or temporarily expose schema 25. Preserve source-specific overlays,
   credentials and configured capacities in the cutover plan; source merge is not adoption.
4. Open the converted copy with an isolated target API and verify authenticated item,
   writer and board reads; rehearse a writer result/next-attempt transition only on that
   disposable copy. Do not run a reconciler or publish external effects from the rehearsal.
5. After source review and operator approval, quiesce API/reconciler/client writes,
   take a fresh supported backup, repeat conversion and verification, and let the owner
   install the converted file at the existing configured database path. Preserve the
   application identity, configuration, credentials, capacity values and reconciler.
   Verify health and existing bindings before resuming dispatch. Retain the original
   file in its documented immutable archive for rollback; never restore an old snapshot
   over active writers or switch back after new writes without reconciling those writes.

Receipt records are copied unchanged. New intake/results hash the complete validated
request, including defaults and nulls; old-format keys can conflict after conversion.
Reconcile any uncertain pre-cutover request against its stored response/current state
before using a new key. There is no general old-digest fallback; intake alone accepts
the exact current and historical default-null fingerprints defined in
[the intake handler](../server/internal/application/application.go), without rewriting receipts.

## Queue storage

Execution snapshots are JSON with indexed stage/status columns, one open execution per item
and one open attempt per execution. A Captain registers a named writer intent after checking
eligibility, pause and the persisted workspace writer budget. The server stores its scoped token digest;
the plaintext credential stays in the worktree's Git directory. `writer/attempt` calls
`intake.claim_attempt` transactionally for that writer's own queued execution, recording the
new attempt, pinned dependency evidence, running state and incremented version. Direct writer
bindings have no timed expiry. Results verify the current open writer's attempt binding in
the write transaction, not a copied credential or synthetic expiry on the attempt.
A committed result ends the attempt and, when immediately
runnable, claims the next stage for the same writer in that transaction.

Questions and waits retain the writer; stopped-writer replacement requires native-session
evidence and preserved local work, not an expired lease. All stage results use the writer
binding; no other PR-stage executor or client SQLite journal exists. Closed snapshots with
retired stage names are normalized once while preserving their timeline and outputs.

The result API accepts scoped stage evidence; trusted reconciler observations verify direct
PR delivery. The operator API provides bounded history, overview/group/filter reads and
conditional ETags; PR facts come only from reconciler observations. See
[direct writers and dispatch](api.md#direct-writers-and-dispatch).
