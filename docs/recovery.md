# Recovery and troubleshooting

Start with [Resume an existing install](resume.md). Never recreate the database or credentials
to recover. Read the API, GitHub and native session state before repeating an external effect.

## Common symptoms

| Symptom | Meaning and action |
| --- | --- |
| Empty queue after restart | Verify the recorded backend and private database selection; do not initialize another store to repair discovery. |
| Port already bound | Leave the intended listener alone. SQLite requires one API per file; independent PostgreSQL APIs still require distinct unused ports and bounded aggregate pools. |
| HTTP 503 with `Retry-After: 1` | Retry the identical idempotent request after the storage outage clears. |
| Queued intake has no writer | Read its shared `pickup` decision in `shift status` or Scribe. In-scope authorized intake needs no per-item charter edit. Launch eligible work; resolve the concrete dependency, hold, readiness, pause or capacity reason for excluded work. |
| Captain pickup scope/readiness is uninitialized | An updated current Captain heartbeat must publish real charter scope and local readiness. Do not infer permanent exclusion or readiness from an empty rollout snapshot. |
| `launch_unconfirmed` | Native create/confirm has not been verified for ten minutes. The wait is visible immediately; recover each wake, not only after this alert. Search fresh full native inventory for the full nonce, confirm a match, or safely replay the same reservation as below. A timeout does not prove no launch. |
| `writer_stopped`, `writer_error`, `no_progress`, `worker_overdue` | Inspect the exact native session and worktree. Resume it or safely replace it; silence alone never authorizes stopping. |
| Runtime repository trust pending | Notify the owner and retain the same writer/session until the owner approves. |
| `no_live_captain` | Verify API/native availability first: resume the same available Captain; wait visibly during shared outage/unknown state. Replace only verified native loss/degradation, respecting handoff grace and charter stop. Existing writers and the reconciler continue. |
| `reconciler_stale`, `observation_stale` | Resume the intended reconciler and inspect its GitHub/API errors. |
| Owner question | Answer through `reply`; see [Work items](work-items.md#answer-a-waiting-item). |

## Writer replacement

Read `shift status`, the writer's nonce/native identity and the actual worktree.
Confirm the old session and all its writers stopped before replacing it with
`shift launch --replaces WRITER`. Keep all commits and uncommitted changes. Registration atomically
revokes the old token and opens an attempt only when the replacement's stage is eligible;
otherwise its binding retains the wait. A stale writer cannot post.
`Repository ID has no checkout mapping` refuses replacement without changing the existing
writer, credential or capacity allocations. Restore the repository's checkout mapping in the
Captain's shift configuration before retrying the same replacement.
If the worktree is unavailable, retain server handoff context and report the missing artifact.
Never reset, clean or discard work to make replacement easier.

For an unconfirmed intent, only its owning Captain acts until it ends, goes stale or abandons
the intent. First search the full native inventory and verify the exact full nonce in
kickoff/metadata; task-first or renamed display titles are not identity. Confirm only
the exact matching session.
If fresh full inventory proves no matching session exists and no native create is in
flight, the owning Captain reruns `shift launch --captain ID --item ITEM`, verifies
the same writer ID and full nonce, then creates/confirms once. A lost registration
reply replays the staged credential; a lost confirmation reply replays the same native
ID. Do not discard/re-reserve an intent simply because its handoff was interrupted.
Incomplete inventory, unavailable kickoff metadata, an uncertain in-flight create or
missing replay credentials means retain the reservation and report the exact blocker.
Reserve/create/confirm one item before reserving another; no second launcher, capacity
bypass or service restart is needed.
Withdraw an intent only after proving launch never happened, or its session stopped.
See [registration and fencing](direct-sessions.md#writer-registration-and-fencing).

## Uncertain result submission

Read `work status` before retrying. `work result --attempt ...` pins the attempt:
it fills stage/version from the current binding and refuses to submit to a different
attempt after a lost response. If the stage advanced, continue that stage rather than
reposting the old result as new work. If the writer gets HTTP 401, stop; its binding may
have ended on completion, withdrawal or replacement. The Captain/owner checks the API
timeline and final output with its own credential. Do not print the credential file,
renew a retired lease, recreate a local journal or launch a second writer to repair
an ambiguous response.

## Contention recovery and adoption

A 503 is not a stopped writer, a successful mutation, or proof that a timed-out request
was never accepted. Keep the same writer and allocations; retry with the original
attempt, expected version and idempotency key after reading current state. Progress and
heartbeats are safe to repeat; never fabricate a successful capacity acquisition. A
known stop or 401 still ends the writer's authority. See
[transaction guidance](development.md#route-permissions-and-transactions).

The service owner adopts the reviewed source through the existing
[deployment procedure](deployment.md#standing-authority-for-compatible-upgrades), not by
starting a second server or pointing it at a new database. The admission cleanup and
async error-response fixes need no schema/journal/configuration change. Before adoption,
take and validate the normal backup, rehearse against a separate copy with the exact
source revision, and record the existing database identity/schema, credentials, open
attempts, writer IDs and Building/Total settings. Coordinate the one owned API restart
with any separately required format conversion; never reset or silently upgrade the store.
Afterward verify health, authenticated control reads, same-writer status/progress and
reconciler heartbeat, and compare the recorded allocations/history. Preserve rollback
artifacts and account for uncertain requests before resuming dispatch. This work item
does not authorize live service, database, credential or configuration changes.

## Back up and restore SQLite

These are server-host-only admin commands, not runner operations. Use the existing server's
environment and absolute `PHALANX_DB`. Backup uses SQLite's snapshot API while the server is up.
The destination directory must exist and support hard links. Commands validate copies and
refuse to overwrite existing files.

These Python admin commands remain supported with the default Go HTTP server.
For a package regression follow [current-data Go rollback](go-server-release.md#current-data-go-rollback)
on the same evolved current database, not the snapshot-restore procedure below.
Never use `server initialize` for recovery; it is only for a new empty installation.

```powershell
python -m phalanx server backup C:\muster\backups\phalanx-01.sqlite3
```

Restore is an operator recovery window, not a writer action. Account for live sessions
and external effects with their owners before rolling state back. Stop the server and
its restart supervisor, choose a fresh database path in an existing directory, restore
there and verify `/health` and authenticated identity after restart. A backup may predate
writer registrations, replies or GitHub effects; reconcile them before resuming dispatch.
Keep the old database until verification and record the new path privately.

```powershell
$env:PHALANX_DB = "C:\muster\db\restored.sqlite3"
python -m phalanx server restore C:\muster\backups\phalanx-01.sqlite3
```

Restart with the recorded service entrypoint/supervisor and restored path. Do not start
a second API process alongside a deployment-managed server. Python HTTP is removed
from current packages; rollback uses a verified previous Go package. See
[deployment and recovery boundaries](architecture.md#deployment-and-recovery-boundaries).

## Local PostgreSQL offline recovery

Run the [native admin](../server/internal/postgres/README.md#explicit-native-command) directly with
PostgreSQL 17 tools and a privately configured `PHALANX_POSTGRES_DSN`; unset `PHALANX_DB`.
SQLite is still the default when `PHALANX_STORAGE` is unset. Conflicting
backend configuration, missing tooling and incompatible backup ledgers fail
without fallback. These commands do not change runners or service configuration.
The [integrated recovery evidence](pilots/postgresql-local.md) uses disposable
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
integrity or foreign-key check, or anything other than schema26. Schema26 means
exactly canonical schema26 or the documented
[retained-26 variant](../server/internal/postgres/README.md#retained-26-import-variant); any other drift is
refused before writing. A retained-26 source keeps its retired
`executions.queue_affinity` and `dispatch_settings.aging_seconds` values in the
migration-5 preservation tables, and the manifest records
`"source_variant": "retained-26"`. Schema, all
rows, sequence heads and one import receipt commit in a single transaction,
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
C:\private\phalanx-postgres.exe backup C:\muster\backups\new-pg-backup
if ($LASTEXITCODE -ne 0) { throw "Backup failed" }
# Privately point PHALANX_POSTGRES_DSN at another NEW EMPTY database.
C:\private\phalanx-postgres.exe restore C:\muster\backups\new-pg-backup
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
[backup-role contract](../server/internal/postgres/README.md#read-only-backup-role).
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

An API/process crash does not itself call for restore. Restart against the same
compatible PostgreSQL database and reconcile original receipts/current state;
durable finalization and dependency cursors resume without incoming HTTP work.
After a bounded container shutdown expires, the nonzero exit is not evidence
that a request failed: lost COMMIT acknowledgement remains unknown.

Reopening the original SQLite file recovers **only its original state**. It
cannot roll back later PostgreSQL writes. Use the current-data PostgreSQL backup
and verified restore for those writes; no reverse migration or production
cutover is implemented or authorized here.
