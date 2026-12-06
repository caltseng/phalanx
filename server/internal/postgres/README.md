# PostgreSQL schema administration

This package owns the physical PostgreSQL 17 schema, explicit administration and
the typed query adapter selected explicitly by the Go HTTP server. SQLite
defaults remain unchanged; explicit PostgreSQL 17 local operation is covered by
[integrated acceptance](../../../docs/pilots/postgresql-local.md), not by a claim
of cloud deployment or service adoption. Python verified-executable dispatch,
atomic schema26 import and checked backup/restore follow the
[offline procedure](../../../docs/recovery.md#local-postgresql-offline-recovery);
isolated local containers are in [containers](../../containers/README.md).
This directory is not a second application state machine.

## Explicit native command

Build it from a clean reviewed revision so `--build-info` reports the pinned commit and schema:

```powershell
$head = git rev-parse HEAD
go -C server build -trimpath -buildvcs=false -ldflags "-X main.revision=$head" -o C:\private\phalanx-postgres.exe ./cmd/phalanx-postgres
if ($LASTEXITCODE -ne 0) { throw "Admin build failed" }
C:\private\phalanx-postgres.exe --build-info
```

Run that exact reviewed binary with `initialize`, `migrate`, `version`,
`import-sqlite SOURCE`, `backup NEW_DIRECTORY` or `restore BACKUP_DIRECTORY`.
All require an explicit `PHALANX_POSTGRES_DSN` URL. For example, on
an **already prepared, disposable local PostgreSQL 17 database**, set the URL
privately to `postgres://<user>:<password>@127.0.0.1:<port>/<database>?sslmode=disable`.
Do not put credentials in command arguments, screenshots, tracked files or logs.
Unix sockets use an empty URL authority host plus URL-encoded `host=/socket/path`;
the URL still specifies user and database. TCP outside literal loopback/localhost
requires `sslmode=verify-full` and an appropriate root certificate.

The URL must name user, database, one host and TLS policy explicitly. Ambient
`PGHOST`, `PGPORT`, `PGUSER`, `PGDATABASE`, `PGPASSWORD`, passfile password and
`PGOPTIONS` cannot substitute for that selection. Conflicting URL host or service/
identity overrides are refused. `PHALANX_DB` must be unset; `PHALANX_STORAGE`
must be `postgres` or unset. There is no fallback, discovery or HTTP listener.
Errors omit connection strings, SQL, arguments and server diagnostic text;
SQLSTATE, operation and safe recovery guidance remain visible. Successful
JSON reports backend, physical migration version, logical SQLite schema26 and
compatibility, never server/user/database identity.

Each invocation caps itself at **two physical connections**, with a four-second
connection timeout, a thirty-second schema-operation deadline (thirty minutes
for explicit import/backup/restore) and two-second
DDL lock timeout. `initialize` requires a dedicated empty UTF-8 PostgreSQL 17
database: foreign objects in any non-system schema, user types/functions/
extensions, an existing `phalanx` schema, and repeat initialization are refused.
It never drops, clears, adopts or repairs an existing database.

`schema_migrations` records ordered versions, embedded file names and SHA-256
of exact LF SQL bytes (`server/.gitattributes` pins LF). Version 1 is the
schema26 logical baseline. A missing/empty ledger, gaps, unknown versions and
name/checksum drift fail visibly. `migrate` validates the complete recorded
prefix, then applies only newer embedded versions in the same transaction.
Never edit a released migration; append a new one and its ordered entry in
`migrationSet`. Initialization, all DDL, seeds and ledger entries commit together.
Interruption rolls back; a missing COMMIT acknowledgement is explicitly unknown.
Reconnect and inspect `version` with the same binary before retrying.

No automatic destructive down-migration exists. Roll back to a binary explicitly
compatible with the current ledger, or restore a verified backup to a **new**
disposable database using the offline import tooling. Old SQLite data cannot recover later
PostgreSQL writes. No source merge authorizes live migration or deployment.

## Schema and role lock contract

The stable schema advisory key is signed bigint **`0x50484c5800000001`**
(`PHLX`, discriminator 1). Administrators use
`pg_try_advisory_xact_lock(key)` and refuse concurrent migrators or active shared
operations instead of hiding a wait. Version inspection takes the shared
transaction counterpart under READ COMMITTED before reading the ledger.
Migration transactions contain no application state-machine work.

The runtime MUST use this sequence, including health:

1. Acquire/pin **one connection from the existing bounded runtime pool** within
   four seconds. Set a two-second lock timeout on that connection.
2. Take `pg_advisory_lock_shared(key)` as a **session lock before BEGIN**.
   No domain read or snapshot may precede it. Do not take a transaction-shared
   lock after BEGIN REPEATABLE READ: a pre-wait snapshot can miss the migration.
3. Begin READ ONLY REPEATABLE READ for reads, or READ COMMITTED for writes;
   verify the exact supported ledger/checksums. Writes then take the separate
   global write-admission transaction lock before any domain read. The runtime owns
   that distinct key and its transaction implementation.
4. Commit/rollback and finish transaction cleanup while still holding the schema
   lock. With an independent bounded cleanup context, unlock via
   `pg_advisory_unlock_shared(key)` on **that same pinned connection** and check
   that it returns true. Reset connection-local settings before releasing it.
5. On uncertain transaction cleanup, connection loss, cancellation during lock
   acquisition, failed/false unlock or unknown COMMIT, discard the physical
   connection (`sql.Conn.Raw` returning `driver.ErrBadConn`), not just its pool
   handle. Never return a possibly session-locked connection to the pool.

The shared session lock blocks DDL until all runtime snapshots/cleanup finish;
the exclusive transaction lock prevents new shared admissions. Connection loss
releases server locks and aborts unfinished work together. No extra lock pool,
unbounded health connection, superuser runtime or HTTP initialization is allowed.
This contract is implemented by the runtime in `store.go`.

The distinct global mutation key is **`0x50484c5800000002`**. Every mutation
callback runs once, under READ COMMITTED after this transaction lock; it is
never blindly retried. Pool admission and lock/deadlock/serialization contention
use the existing retryable 503/`Retry-After: 1` contract. A lost COMMIT
acknowledgement is explicitly unknown, not contention or success: reconcile
the original receipt/current state. The shared `../sqlstore` query layer numbers
placeholders, binds bytea/0-or-1 parameters and translates driver errors at the
query/scan boundary. Both backends use the same typed transaction methods with
explicit dialect fragments, not a runtime SQLite-to-PostgreSQL query emulator.

The **admin owner** owns the database/schema/tables/functions. It needs ordinary
database CREATE/schema ownership, not superuser. The operator separately creates
a runtime role (no CREATEDB/CREATEROLE, no ownership/membership in admin). As the
owner, grant:

```sql
GRANT USAGE ON SCHEMA phalanx TO runtime_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA phalanx TO runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.schema_migrations FROM runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.import_receipt FROM runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.retained_execution_affinity, phalanx.retained_dispatch_aging FROM runtime_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA phalanx TO runtime_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA phalanx TO runtime_role;
```

Do not grant CREATE, TRUNCATE, REFERENCES, TRIGGER, ledger writes or admin role
membership. Reapply explicit grants when a future migration adds objects; do
not use blanket default privileges that accidentally grant ledger mutation.
Functions use invoker authority and controlled `search_path`, not SECURITY
DEFINER. PUBLIC schema/function permissions are revoked by initialization.
The database owner controls CONNECT and other database-level grants separately.
No role/credential provisioning command is included.

### Read-only backup role

A separate **backup role** may run `phalanx-postgres backup`. It is LOGIN,
NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOREPLICATION, NOBYPASSRLS, INHERIT,
not a member of the owner or runtime role, and holds exactly:

```sql
-- As a role holding ADMIN on pg_read_all_data:
GRANT pg_read_all_data TO backup_role;
-- As the schema owner (no WITH GRANT OPTION):
GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO backup_role;
-- As the database owner: PostgreSQL grants TEMPORARY to PUBLIC by default.
REVOKE TEMPORARY ON DATABASE phalanx_db FROM PUBLIC;
```

`pg_read_all_data` supplies SELECT on every table/sequence and schema USAGE,
but no function EXECUTE. Partial indexes on `executions` and `session_archives`
call `phalanx.bytes(text)` in their predicates, and the planner folds those
predicates for any query on those tables, so without the helper grant even
`SELECT count(*)` fails with SQLSTATE 42501. Backup checks
`has_function_privilege('phalanx.bytes(text)', 'EXECUTE')` first and refuses
with the corrective GRANT rather than failing midway. No other function
EXECUTE is needed.

The role stays denied INSERT/UPDATE/DELETE/TRUNCATE, CREATE in `phalanx`,
temporary tables (after the REVOKE above), `nextval`/`setval`, EXECUTE on
every other `phalanx` function, and onward grants (it holds no grant option).
Verify the exact helper ACL as the owner:

```sql
SELECT a.grantee::regrole, a.is_grantable
FROM pg_proc p, aclexplode(p.proacl) a
WHERE p.oid = 'phalanx.bytes(text)'::regprocedure
  AND a.grantee IN ('backup_role'::regrole::oid, 0);
-- expected: exactly one row, backup_role, false (no PUBLIC row)
SELECT has_function_privilege('backup_role', 'phalanx.bytes(text)', 'EXECUTE');
```

**Reapply after restore or migration.** Restore uses `--no-acl` and recreates
every function, so all explicit grants (runtime and backup) are absent on the
restored database; restore revokes the resulting PUBLIC schema/function access.
A migration that drops and recreates a function also discards its grants.
After every `restore`, and after any `migrate` that touches `phalanx.bytes`,
reapply the GRANTs above as the owner and rerun the verification queries before
the next scheduled backup. Globals (roles, memberships and passwords) are not
part of a Phalanx backup; see
[Back up and restore PostgreSQL](../../../docs/recovery.md#back-up-and-restore-postgresql)
for the tested PG17 globals procedure.

## Exhaustive schema26 logical mapping

[`001_schema26.sql`](migrations/001_schema26.sql) is the field-by-field map:
**every named source column exists under the identical table/column name and
logical order**. `TestPostgresSchemaInventory` compares all 30 source tables,
all named/hidden generated columns/types in ordinal order, rowid identities,
FK/CHECK counts, and all explicit indexes
against the canonical Go SQLite fixture; that fixture is checked against Python
canonical initialization by the existing suite.

Migration 4 stores JSON columns (including the import manifest) as **text with
C collation**, preserving their original spelling, whitespace and numeric tokens.
Other SQLite `TEXT` fields retain **bytea containing original UTF-8 bytes**;
SQL NULL remains SQL NULL. There is no JSONB normalization or reserialization.
Bytea lexicographic comparison preserves UTF-8/BINARY identifier/timestamp ordering;
native text min/max and ASCII lower use explicit C collation. The HTTP boundary
rejects decoded U+0000 in JSON keys/values with 422 on both backends; literal
`\\u0000` text remains distinct and valid.

PostgreSQL B-tree entries cannot hold arbitrary incompressible 16,000-character
remotes or unbounded validated PR URLs. Therefore repository-remote uniqueness
and the observation composite logical key use **bounded digest indexes plus
exact byte comparisons**, not full-value B-trees or UNIQUE(hash).
`uniqueness_buckets` is additional physical index-support metadata, not domain
state or an import source table. BEFORE triggers write/toggle a bucket row
before comparing complete original values. Equal hashes serialize; distinct
values with a hash collision remain allowed. The bucket-row write also fences
stale REPEATABLE READ snapshots with serialization failure rather than admitting
duplicates. Deletes participate; empty buckets may remain as harmless metadata.
These triggers return SQLSTATE 23505 on exact duplicates. The runtime translates
the corresponding SQLite upsert operations under its serialized mutation
transaction instead of targeting a nonexistent full-value B-tree ON CONFLICT
key. Import keeps these triggers enabled or rebuilds/validates their buckets
transactionally before admitting writes. No source FK references either
replaced logical unique key.

Every declared SQLite INTEGER maps to **bigint**, including milliseconds,
nanosecond scheduling, counters, revisions, issue numbers and Boolean 0/1
columns. Existing range/Boolean checks remain explicit; no int32 time/counter
truncation. Existing unconstrained columns are not silently tightened.

| Tables (all original fields preserved) | Logical behavior / order |
| --- | --- |
| `repositories`, `work_items` | Remote uniqueness/nonblank; repository FK; raw request JSON; generated label. |
| `executions` | Item/previous/queue repository FKs, same-item previous chain uniqueness, positive version, required stage/status, terminal/final-output presence/type, partial one-open-execution; queue/retry/dependency fields and handoff head. |
| `attempts`, `transition_history` | One open attempt; execution/stage and history composite version keys/FKs; immutable event/state payload bytes by existing application behavior. |
| `report_drafts`, `reports`, `report_finalizations` | Nonblank report bytes; exact revision and history/intent FK; persisted failures/due time. |
| `request_receipts` | Composite scope/key uniqueness, historical digest and exact JSON response bytes. **Captain-removal evidence is the `captain-removal` receipt, not a missing extra table.** |
| `dispatch_settings` | Singleton id=1; paused 0/1, positive Total/Building; seed `(1,0,10,5)`. |
| `captains`, `writers` | Parent/replacement/attempt/item/execution/Captain FKs, state checks, nonce/token uniqueness, one open writer, capacity/reinforcement/compaction/progress/session/end evidence. |
| `flags`, `writer_usage`, `reconciler_heartbeats`, `captain_actions` | Original compound keys, owner/recovery reasons, usage sequence/raw snapshots/failures and heartbeat/action history. |
| `github_observations`, `local_check_results` | WITHOUT ROWID composite-key ordering, exact observation/failure bytes, original version/head/digest and checked/observed times. |
| `work_dependencies` | WITHOUT ROWID item/upstream key, both FKs, no self-edge and milestone enumeration; reverse index. |
| `dependency_refresh_jobs`, `dependency_audit` | Durable cursor, int64 schedule; audit seed `(1,NULL)`. |
| `issue_scout_settings`, `issue_scout_passes`, `issue_sources`, `issue_scout_decisions` | Settings seed/defaults, one active pass, lease/claim/retry/failure/cursor/count fields, issue/Captain/item FKs, decision history and owner inbox index. |
| `operator_progress`, `operator_pr`, `operator_change` | Transactional progress/revision, latest PR/check projection and change token; initial opaque token seed. |
| `session_archives`, `item_titles` | Archive outcome enum and unresolved index; revision-fenced owner-only title history, including nullable cleared title. |

Every source rowid table gets **`insertion_order bigint GENERATED BY DEFAULT AS
IDENTITY UNIQUE NOT NULL`**, appended logically outside the source columns.
Import must explicitly supply original per-table rowid order and advance each
sequence above its maximum before new writes. Runtime queries replacing rowid
must use this identity, especially Captains, writers, actions and scout passes.
The three WITHOUT ROWID tables (`work_dependencies`, `github_observations`,
`local_check_results`) retain composite-key ordering, no invented source rowid.
The observation projection explicitly breaks equal timestamp ties by its source
composite key; it never relies on PostgreSQL heap/index coincidence.

Source label/stage/status virtual columns become stored generated bytea columns.
Outcome is computed/overwritten by a BEFORE trigger (PostgreSQL generated columns
cannot reference other generated columns): failed/cancelled, nonterminal NULL,
present report reference **including JSON null**, text merge commit, draft true/1,
then ready. Missing final_output differs from JSON null; the original checks
enforce it. Typeless `operator_pr` values are bytea: strings decode losslessly,
numbers/booleans/objects retain JSON spelling; the adapter parses typed numeric/
Boolean projections rather than comparing them as SQLite integers.

Raw JSON validity uses PostgreSQL **json, not jsonb**, as an ephemeral cast.
Native `->`, `->>` and path operators replace the former hand-written byte parser.
Duplicate object members follow PostgreSQL's last-member behavior (HTTP decoding
already keeps the last member). Object/array projections compact only structural
whitespace without changing string escapes or numeric spelling; whitespace-only
state updates do not advance wait progress. Stored payloads and canonical request
digests are not rewritten.

Source trigger effects stay inside their mutation transaction:

| SQLite triggers | PostgreSQL implementation |
| --- | --- |
| `operator_progress_insert` | AFTER INSERT creates progress at created time and wait time when non-null. |
| `operator_progress_update`, `operator_revision_round` | AFTER state JSON UPDATE updates advancement/wait and increments round only on entry into development/report_drafting from another stage. |
| `operator_pr_insert`, `operator_pr_update` | AFTER observation INSERT / last-observed UPDATE recomputes latest projection with deterministic source-key tie-break. |
| Thirty `operator_change_<table>_<event>` triggers | Same ten source tables/events, row-level invalidation; rolled-back mutations cannot persist a token. |
| `operator_change_item_titles` | AFTER INSERT invalidation; no UPDATE/DELETE behavior added. |

All source explicit indexes/partial predicates, logical unique keys/FKs/checks
and four seeds are in migration 1; the two unbounded unique keys use the exact
collision-safe implementation above. Nonblank checks retain SQLite's existing
length-before-first-NUL behavior without altering any stored bytes. Operator tokens remain opaque uppercase
hex UUID values, with no crypto extension or superuser requirement. Receipt,
title and removal immutability remains enforced by application operations as in
SQLite; do not invent destructive maintenance SQL.

## Retained-26 import variant

`import-sqlite` accepts exactly two source DDL identities: canonical schema26
and the documented retained-26 variant (identity
`e328848b472db4bd7c9122e9148dac15d99b2be101e2dc90378d71a3d90b1f6f`; see
[Go server compatibility](../../../docs/archive/go-server-compatibility.md)).
Retained-26 adds `executions.queue_affinity` and
`dispatch_settings.aging_seconds`, includes `queue_affinity` in the
`queue_heads`/`queue_stage_heads` keys, adds index `github_observations_latest`,
and uses an older `captains.pickup_json` default. The import keeps the canonical
PostgreSQL schema. It copies every retired column value byte-for-byte into
`retained_execution_affinity(execution_id, queue_affinity)` and
`retained_dispatch_aging(id, aging_seconds)`, one row per source row, including
empty affinities. Verification rebuilds each complete source row from these
tables, so a missing or changed preserved value makes the logical digest differ
and rolls back the whole import. Runtime does not use retired columns, and the
source DDL-only differences (indexes and defaults) leave no data. Any other DDL
drift, including retained-26 plus further changes, is still refused.

## Real PostgreSQL verification

Use an explicitly prepared **synthetic, disposable PostgreSQL 17 cluster**,
loopback-only with isolated test credentials. Never point tests at a live server.
`PHALANX_TEST_POSTGRES_DSN` selects its test control connection; the harness
creates/drops uniquely named `phalanx_pg02_test_*` databases. Control needs
CREATEDB and CREATEROLE for the isolated least-privilege test, and ADMIN on
`pg_read_all_data` for the backup-role test (a superuser control in the
acceptance harness); neither application nor schema administrator needs those
cluster-level test permissions. With `PHALANX_PG_BIN` set,
`TestPostgresGlobalsRestoreDifferentBootstrap` also starts two private
synthetic clusters with different bootstrap superusers.

Set `PHALANX_REQUIRE_POSTGRES_TESTS=1` to fail rather than skip without the DSN,
then run `go -C server test -count=1 -v ./internal/postgres ./cmd/phalanx-postgres`
through the prepared repository checks environment. Tests cover the complete
column/type/order/index/FK/check inventory, foreign/partial/repeat refusal, unknown version/checksum
drift, concurrent migrator refusal, transactional DDL rollback, NUL/Unicode/
numeric spelling/null/absent/exact receipts, equal timestamps, projection/
progress invalidation, constraints, large incompressible indexed strings,
forced hash collisions/concurrent/stale-snapshot uniqueness and nonsuperuser
admin/runtime separation. The backup-role test proves the helper grant is
required, sufficient for a verified backup and lost on restore, and that every
denied right above stays denied; the globals test proves verbatim replay fails
atomically and the documented adaptation restores identical role attributes
and membership options. Backend termination verifies server-side rollback
and waits for the terminated session's cleanup before retrying initialization.
The shared query layer has focused storage-contract tests on SQLite and real
PostgreSQL for callback-visible failures, optional lookups, lossless strings,
numeric identity and timeline evidence. Runtime tests cover bounded
physical-pool/health exhaustion and recovery; schema/write
admission, repeatable snapshots, lost COMMIT acknowledgement and terminated
backend reconciliation; panic cleanup; next-transaction compatibility; and
peer-safe dependency startup/half-batch recovery. Migration 2 appends the
lossless ASCII-only `ascii_lower(bytea)` helper used by literal search and URL
matching; migration 1 remains unchanged. Apply migration 2 explicitly with the
native admin tool before opening a migration-1 database with this runtime.
The import tooling appends migration 3 for the completed import receipt and runtime recovery
fence check. Explicitly apply the full current ledger with `migrate` before
opening an older preview database; startup never upgrades it.
Migration 4 converts JSON bytea to text and drops the custom JSON navigation,
string-decoding and ASCII-lower functions. Earlier migrations remain immutable.
An incompatible existing NUL in a generated JSON projection aborts the complete
migration transaction; no data is silently stripped or reset. Resolve such data
explicitly under the data owner's authority before retrying.
Migration 5 adds the owner-only `retained_execution_affinity` and
`retained_dispatch_aging` preservation tables used by retained-26 imports (see
below). Runtime never reads or writes them; apply it with `migrate` before
opening a version-4 database with this runtime.

`tests/test_postgres_http.py` uses two independent **actual Go server processes**
and unchanged Python HTTP clients on one disposable database. It covers
same/changed-payload receipt races, capacity/admission/replacement fences, stale
attempts/nonces, savepoint failure and restart finalization, exact immutable
intent receipt replay, and scout claim/page fencing. Select the reviewed server
with `PHALANX_TEST_SERVER`, the native schema binary with
`PHALANX_TEST_POSTGRES_ADMIN`, and compatible local psql with
`PHALANX_TEST_PSQL`; use the same explicit test DSN/required-test flag above.
The test creates/drops uniquely named `phalanx_pg03_http_*` databases and never
places DSNs in command arguments. Run the module through the repository's
prepared checks environment. The required `postgres` CI job runs
`tests/postgres_acceptance.py`, which owns its PostgreSQL 17 cluster, generated
credentials and exact-process cleanup; no existing DSN is used by that harness.
It runs these native tests and repeated barrier-controlled production-process
races, SQL-gated process kills, real wire COMMIT-acknowledgement loss, PostgreSQL
restart and idle finalization/refresh recovery. It retains exact test identities,
counts, versions and command outcomes in credential-free artifacts; missing tools
or skipped required tests fail the job and the `Tests` aggregate. See
[development](../../../docs/development.md#real-postgresql-concurrency-and-recovery)
for local invocation. This is not adoption evidence.
