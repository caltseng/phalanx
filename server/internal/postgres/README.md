# PostgreSQL schema administration

This package owns the PostgreSQL 17 schema, its explicit administration and the
store the Go HTTP server opens with `PHALANX_STORAGE=postgres`. PostgreSQL is the
production backend ([storage and deployment modes](../../../README.md#storage-and-deployment-modes));
local servers default to SQLite. Import, backup and restore follow the
[recovery procedure](../../../docs/recovery.md#local-postgresql-offline-recovery);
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

`schema_migrations` records each applied version with its file name and SHA-256.
Gaps, unknown versions and checksum drift fail visibly; `migrate` applies only
newer embedded versions in one transaction. Never edit a released migration:
append a new file and its entry in `migrationSet` (`admin.go`). Startup never
migrates, so run `migrate` before opening an older database. A missing COMMIT
acknowledgement is unknown; inspect `version` with the same binary before
retrying. There is no down-migration: roll back to a binary compatible with the
current ledger or restore a verified backup into a new database.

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
membership, and do not use default privileges. Reapply these grants when a
migration adds objects. CONNECT and other database-level grants stay with the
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
[Back up and restore PostgreSQL](../../../docs/recovery.md#back-up-and-restore-postgresql).

## Retained-26 import variant

`import-sqlite` accepts canonical schema26 and one retained-26 variant, which
adds `executions.queue_affinity` and `dispatch_settings.aging_seconds`. The
import keeps the canonical schema and copies those values byte-for-byte into
the owner-only `retained_execution_affinity` and `retained_dispatch_aging`
tables, which runtime never reads. Verification rebuilds every source row from
them, so any lost value rolls back the whole import. Any other DDL drift is refused.

## Tests

Run `go -C server test ./internal/postgres ./cmd/phalanx-postgres` with
`PHALANX_TEST_POSTGRES_DSN` pointing at a disposable PostgreSQL 17 cluster, never
a live server; `PHALANX_REQUIRE_POSTGRES_TESTS=1` fails instead of skipping. CI's
`postgres` job runs [`tests/postgres_acceptance.py`](../../../tests/postgres_acceptance.py),
which owns its own cluster.
