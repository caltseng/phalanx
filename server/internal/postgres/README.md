# PostgreSQL schema administration

This package owns the PostgreSQL 17 schema, its explicit administration and the
store the Go HTTP server opens with `PHALANX_STORAGE=postgres`. Offline SQLite import and
backup/restore live in [`pgadmin`](pgadmin), which only the admin command links, so the
runtime store does not depend on the SQLite backend. PostgreSQL is the
production backend ([storage and deployment modes](../../../README.md#storage-and-deployment-modes));
local servers default to SQLite. Import, backup and restore follow the
[offline recovery procedure](#offline-recovery);
disposable local containers are in [containers](../../containers/README.md).
Locking, timeouts and transaction rules live in the code (`store.go`, `admin.go`).

## Explicit native command

Build it from a clean reviewed revision so `--build-info` reports the pinned commit and schema:

```powershell
$head = git rev-parse HEAD
go -C server build -trimpath -buildvcs=false -ldflags "-X main.revision=$head" -o C:\private\phalanx-postgres.exe ./cmd/phalanx-postgres
if ($LASTEXITCODE -ne 0) { throw "Admin build failed" }
C:\private\phalanx-postgres.exe --build-info
```

Run that reviewed binary with `initialize`, `migrate`, `version`, `import-sqlite SOURCE`,
`backup NEW_DIRECTORY` or `restore BACKUP_DIRECTORY`. It starts no HTTP listener.

Every command requires an explicit `PHALANX_POSTGRES_DSN` URL naming user, database,
one host and TLS policy, for example
`postgres://<user>:<password>@127.0.0.1:<port>/<database>?sslmode=disable` for a
loopback database. Unix sockets use an empty host plus URL-encoded
`host=/socket/path`. TCP outside literal loopback/localhost requires
`sslmode=verify-full`. Ambient `PG*` variables and passfiles cannot substitute
for the URL. `PHALANX_DB` must be unset and `PHALANX_STORAGE` must be `postgres`
or unset. Keep credentials out of arguments, tracked files and logs; errors omit
connection strings and SQL.

`initialize` requires a dedicated empty UTF-8 PostgreSQL 17 database and never
drops, adopts or repairs an existing one.

## Migrations

`schema_migrations` records each applied version with its file name, SHA-256 and
whether it is declared additive. Gaps, unknown versions and checksum drift fail
visibly; `migrate` applies only newer embedded versions in one transaction and
records released declarations on older rows. Never edit a released migration or
its declaration: append a new SQL file and its entry in [`migration-ledger.json`](migration-ledger.json),
then increment `SchemaVersion` in `admin.go`. The runtime and deploy planner both
read the ordered `[filename, additive]` pairs. During the December 2026 transition
the planner also recognizes two exact schema-9 pre-manifest `admin.go` blobs.
Other pre-manifest builds need the [operator upgrade procedure](../../../docs/deployment.md#standing-authority-for-compatible-upgrades).
Remove the bridge once the serving and eligible rollback revisions all carry the manifest.
A build keeps serving a ledger whose newer versions are all recorded additive and
refuses undeclared ones; see [additive migrations](#additive-migrations).
Startup never migrates, so run `migrate` before opening an older database. A
missing COMMIT acknowledgement is unknown; inspect `version` with the same binary
before retrying. There is no down-migration: roll back to a binary compatible with
the current ledger or restore a verified backup into a new database.

### Additive migrations

A migration is **additive** when every earlier build's queries keep working after it:
it adds tables, indexes, triggers, or nullable or defaulted columns, and drops,
renames, retypes, constrains or rewrites nothing. Its author declares it in
`migration-ledger.json`; reviewers check the declaration against the SQL.
Starting with 006, the released migrations are declared additive in the manifest.
SQLite's `upgrade` records additive upgrades in `additive_upgrades`, which the schema
identity ignores.

- Current builds serve a ledger whose newer versions are all
  recorded additive and refuses unknown, undeclared, gapped or drifted ones; `version`
  reports them as `additive_ahead`. Earlier builds, including `5df2936`, refuse any newer
  version.
- The [deploy pipeline](../../../docs/deployment.md#automatic-cloud-run-deployment) plans a
  deploy when the serving commit is tolerant and the candidate only appends declared
  additive migrations. The candidate cannot start or pass `/health` until the database
  holds them, so the run fails before traffic moves if nobody has migrated; rerun it
  afterwards. The previous revision keeps serving, so the traffic restore is a compatible
  rollback.
- Migrate first, then deploy, with the reviewed admin binary of the pinned candidate,
  as the admin owner, with `PHALANX_POSTGRES_RUNTIME_ROLE` set (see
  [roles and grants](#roles-and-grants)). Retry if it reports the schema in use.

**Historical rollout of 006-008 (before the manifest).** The starting revision, `5df2936`, refuses a newer
ledger, so this rollout requires a tolerant build before migrating:

1. Through the [operator upgrade procedure](../../../docs/deployment.md#standing-authority-for-compatible-upgrades),
   deploy a serving-line backport: `5df2936` plus only the ledger tolerance
   (`AdditiveLedger`, the `migrationFiles` list with 001-005 undeclared, and the tolerant
   `inspect`). Keep its commit on a branch or tag so the pipeline can read it. It needs
   no migration, and `5df2936` stays its compatible rollback.
2. Rehearse on a disposable copy: the backport serves the schema-5 copy, `migrate` with
   the pinned main admin binary succeeds, then both the backport and the candidate serve
   the migrated copy.
3. Back up and `migrate` production. The backport keeps serving and is the rollback.
4. Rerun the pipeline for the `main` head. Later additive migrations follow
   the same migrate-then-deploy order with the previous main revision as rollback.

## Roles and grants

The **admin owner** owns the database, schema and objects; it needs ordinary
CREATE/ownership, not superuser. The operator creates a separate runtime role (no
CREATEDB/CREATEROLE, no membership in the owner) and, as the owner, grants:

```sql
GRANT USAGE ON SCHEMA phalanx TO runtime_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA phalanx TO runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.schema_migrations FROM runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.import_receipt FROM runtime_role;
REVOKE INSERT, UPDATE, DELETE ON phalanx.retained_execution_affinity, phalanx.retained_dispatch_aging FROM runtime_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA phalanx TO runtime_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA phalanx TO runtime_role;
```

Do not grant CREATE, TRUNCATE, REFERENCES, TRIGGER, ledger writes or owner
membership, and do not use default privileges. `initialize` and `migrate` apply
exactly these grants (`RuntimeGrants`) in their transaction to the separate role
named by `PHALANX_POSTGRES_RUNTIME_ROLE`, and refuse to commit while any separate
non-superuser role holding INSERT on `phalanx.executions` lacks them on any
object. Set it whenever a migration adds objects. CONNECT and other database-level grants stay with the
database owner. No role or credential provisioning command is included.

### Read-only backup role

A separate LOGIN backup role (NOSUPERUSER, NOCREATEDB, NOCREATEROLE,
NOREPLICATION, NOBYPASSRLS, not a member of the owner or runtime role) may run
`phalanx-postgres backup`. It holds exactly:

```sql
-- As a role holding ADMIN on pg_read_all_data:
GRANT pg_read_all_data TO backup_role;
-- As the schema owner (no WITH GRANT OPTION):
GRANT EXECUTE ON FUNCTION phalanx.bytes(text) TO backup_role;
-- As the database owner: PostgreSQL grants TEMPORARY to PUBLIC by default.
REVOKE TEMPORARY ON DATABASE phalanx_db FROM PUBLIC;
```

Partial indexes on `executions` and `session_archives` call `phalanx.bytes(text)`,
so reads of those tables fail with SQLSTATE 42501 without that grant; backup
checks it first and prints the corrective GRANT.
Verify the helper ACL as the owner:

```sql
SELECT a.grantee::regrole, a.is_grantable
FROM pg_proc p, aclexplode(p.proacl) a
WHERE p.oid = 'phalanx.bytes(text)'::regprocedure
  AND a.grantee IN ('backup_role'::regrole::oid, 0);
-- expected: exactly one row, backup_role, false (no PUBLIC row)
SELECT has_function_privilege('backup_role', 'phalanx.bytes(text)', 'EXECUTE');
```

**Reapply after restore or migration.** Restore recreates every function without
ACLs, so all runtime and backup grants are absent afterwards; a migration that
recreates `phalanx.bytes` also drops its grants. After every `restore`, and any
such `migrate`, reapply the grants above and rerun the verification before the
next backup. Roles and passwords are not part of a Phalanx backup; see
[Restore PostgreSQL 17 roles](#restore-postgresql-17-roles-onto-a-different-bootstrap-superuser).

## Offline recovery

Run the [native admin](#explicit-native-command) directly with
PostgreSQL 17 tools and a privately configured `PHALANX_POSTGRES_DSN`; unset `PHALANX_DB`.
SQLite is still the default when `PHALANX_STORAGE` is unset. Conflicting
backend configuration, missing tooling and incompatible backup ledgers fail
without fallback. These commands do not change runners or service configuration.
The [integrated recovery evidence](../../../docs/pilots/postgresql-local.md) uses disposable
PostgreSQL 17 databases, never copies of a live muster.

### Import an existing SQLite store

```powershell
$env:PHALANX_STORAGE = "postgres"
Remove-Item Env:\PHALANX_DB -ErrorAction SilentlyContinue
# PHALANX_POSTGRES_DSN names a NEW empty dedicated database; set it privately.
C:\private\phalanx-postgres.exe import-sqlite C:\muster\db\phalanx.sqlite3
if ($LASTEXITCODE -ne 0) { throw "Import failed; inspect the sanitized verification output" }
```

Do not initialize the import target. The importer holds the SQLite service lock,
reads one consistent read-only snapshot, and refuses unknown DDL, a failed
integrity or foreign-key check, or an unsupported version before writing. It accepts
exactly canonical schema26 through the importer's current SQLite schema, plus the
documented [retained-26 variant](#retained-26-import-variant). Tables absent from an
older source keep their initialized PostgreSQL state (empty for tables such as
`captain_briefings`); absent columns keep their target defaults.
Schema, all rows, sequence heads and one import receipt commit in a single transaction,
and only after every table's source and target row counts and logical digests
match. The sanitized manifest omits paths, DSNs, tokens and row contents.
An interrupted import leaves nothing behind. A retry refuses a nonempty target
unless it is the same unchanged source, which replays its original receipt;
treat an unknown COMMIT the same way, by retrying that identical source.

### Back up and restore PostgreSQL

Stop all processes using the selected PostgreSQL database before offline backup
or restore. Set `PHALANX_PG_BIN` to reviewed PostgreSQL 17 tools; the admin checks
their versions and never passes the DSN or password on the command line.

```powershell
$env:PHALANX_PG_BIN = "C:\reviewed-postgresql17\bin"
C:\private\phalanx-postgres.exe backup C:\muster\backups\pg-backup
if ($LASTEXITCODE -ne 0) { throw "Backup failed" }
# Privately point PHALANX_POSTGRES_DSN at another NEW EMPTY database.
C:\private\phalanx-postgres.exe restore C:\muster\backups\pg-backup
if ($LASTEXITCODE -ne 0) { throw "Restore failed; the target stays fenced" }
```

Backup writes a **new owner-only private directory**, containing `database.dump`
and a sanitized version/checksum/logical-digest manifest. Restore accepts only a
trusted matching artifact into a **new empty dedicated database**; adjacent
checksums detect corruption, not provenance or permission to execute an
untrusted PostgreSQL archive. Keep independent backup provenance/hash evidence.
Do not initialize the destination before restore.

Failed or interrupted restore leaves a durable `public.phalanx_restore_fence`.
The Go runtime refuses a fenced database, even if its migration ledger exists.
Never delete that fence to recover: correct the reported cause and restore into
another new disposable destination. A tool failure or logical mismatch is not
a verified restore. Inspect unknown COMMIT outcomes offline with the same binary.
Verify health, authenticated state, exact receipts and the post-backup/restart
boundary before any separately authorized service adoption.

Restore does not carry grants (`--no-acl`). As the owner, reapply the runtime
grants and the backup role's `GRANT EXECUTE ON FUNCTION phalanx.bytes(text)`,
then verify them as described in the
[backup-role contract](#read-only-backup-role).
Do the same after any `migrate` that recreates `phalanx.bytes`. Backup refuses
with that exact GRANT if the helper EXECUTE is missing.

#### Restore PostgreSQL 17 roles onto a different bootstrap superuser

Roles, memberships and password verifiers live in a separately protected
`pg_dumpall --globals-only` artifact, which is as sensitive as credentials:
never print, paste or log it. Replaying it verbatim fails on a cluster whose
bootstrap superuser differs from the origin's: PG17 writes
`GRANT pg_read_all_data TO backup_role ... GRANTED BY <origin bootstrap>`, and
the destination refuses to grant as that role. Even on a matching bootstrap
under `ON_ERROR_STOP`, the archived `CREATE ROLE <bootstrap>` fails because the
role exists; tolerating errors is not a verified restore. Instead:

1. Verify the artifact's independently recorded SHA-256. Never edit it.
2. In a new private reviewed file, equally protected, copy only the Phalanx
   roles' verbatim `CREATE ROLE <role>;` and `ALTER ROLE <role> WITH ...` lines
   (never the origin bootstrap or other unrelated roles). Restate each needed
   membership without `GRANTED BY`, keeping its archived options, for example
   `GRANT pg_read_all_data TO backup_role WITH INHERIT TRUE;`.
3. Apply it atomically as a destination **superuser**: PG17 refuses the
   archived `NOSUPERUSER`, `NOREPLICATION` and `NOBYPASSRLS` clauses from a
   non-superuser role administrator, so a CREATEROLE role cannot replay them:
   `psql -X -v ON_ERROR_STOP=1 --single-transaction --file <reviewed file>`,
   with the connection supplied through the PG environment, not argv.
4. Verify `pg_roles` attributes (superuser, inherit, createrole, createdb,
   login, replication, bypassrls, connection limit, valid until) and
   `pg_auth_members` admin/inherit/set options match the origin. Only the
   grantor differs. Confirm each role logs in with its archived password.
5. Create the new empty database owned by the owner role, run `restore` as the
   owner, then reapply and verify grants as above. Recheck the artifact hash,
   then delete the reviewed file securely.

`TestPostgresGlobalsRestoreDifferentBootstrap` exercises this procedure on two
synthetic disposable clusters.

Reopening the original SQLite file recovers only its pre-import state; it cannot roll
back later PostgreSQL writes. Use the PostgreSQL backup and verified restore for those.

## Retained-26 import variant

The importer accepts only the exact layout reproduced by `retainedImportSource`
in [`pgadmin/import_test.go`](pgadmin/import_test.go). It keeps the canonical
target schema and copies the retained `executions.queue_affinity` and
`dispatch_settings.aging_seconds` values byte-for-byte into
the owner-only `retained_execution_affinity` and `retained_dispatch_aging`
tables, which runtime never reads, and the manifest records
`"source_variant": "retained-26"`. Verification rebuilds every source row from
them, so any lost value rolls back the whole import. Any other DDL drift is refused.

## Tests

Run `go -C server test ./internal/postgres/... ./cmd/phalanx-postgres` with
`PHALANX_TEST_POSTGRES_DSN` pointing at a disposable PostgreSQL 17 cluster, never
a live server; `PHALANX_REQUIRE_POSTGRES_TESTS=1` fails instead of skipping. CI's
`postgres` job runs [`tests/postgres_acceptance.py`](../../../tests/postgres_acceptance.py),
which owns its own cluster.

Go tests in `postgres` and `pgadmin` share [`pgtest`](pgtest/fixture.go) for
per-test databases and owned clusters. The TLS and role-restore tests start their
own loopback clusters using tools from `PHALANX_PG_BIN`. In required mode those
tests need the tools but not a DSN; tests that create a database still require a DSN.
