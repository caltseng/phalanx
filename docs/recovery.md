# Recovery and troubleshooting

Start with [Resume an existing install](resume.md). Never recreate the database or credentials
to recover. Read the API, GitHub and native session state before repeating an external effect.

## Common symptoms

| Symptom | Meaning and action |
| --- | --- |
| Empty queue after restart | Verify the recorded backend and private database selection; do not initialize another store to repair discovery. |
| Port already bound | Leave the intended listener alone. SQLite allows one API per file; PostgreSQL APIs need distinct unused ports and bounded aggregate pools. |
| HTTP 503 with `Retry-After: 1` | Retry the identical idempotent request after the storage outage clears. |
| Queued intake has no writer | Read `pickup` in `shift status` or Scribe. Registered repos need no charter entry. Launch eligible work or resolve the reported checkout, runner, trust, dependency, hold, pause or capacity blocker. |
| Pickup scope/readiness is uninitialized | Heartbeat the named Captain with the current client and runner configuration to publish verified repository readiness. |
| A Captain last reported the repository ready but is stale | Heartbeat the named active Captain to refresh its readiness. If it is ending, complete the handoff and heartbeat its active successor. A checkout or trust problem reported by another Captain applies only to that runner. |
| `launch_unconfirmed` | Native create/confirm is unverified after ten minutes. Recover on every wake as in [writer replacement](#writer-replacement); a timeout does not prove no launch. |
| `writer_stopped`, `writer_error`, `no_progress`, `worker_overdue` | Inspect the exact native session and worktree. Resume it or safely replace it; silence alone never authorizes stopping. |
| Runtime repository trust pending | Notify the owner and retain the same writer/session until the owner approves. |
| `no_live_captain` | Resume the same Captain if available; wait visibly during a shared outage. Replace only verified native loss, respecting handoff grace and charter stop. Writers and the reconciler continue. |
| `reconciler_stale`, `observation_stale` | Resume the intended reconciler and inspect its GitHub/API errors. |
| Owner question | Answer through `reply`; see [Work items](work-items.md#answer-a-waiting-item). |

## Writer replacement

Read `shift status`, the writer's nonce/native identity and the actual worktree.
Confirm the old session and all its writers stopped before replacing it with
`shift launch --replaces WRITER`. Keep all commits and uncommitted changes. Registration
atomically revokes the old token, so a stale writer cannot post.
If replacement reports `Repository ID has no checkout mapping`, nothing changed: restore the
mapping in the Captain's shift configuration and retry the same replacement.
If the worktree is unavailable, retain server handoff context and report the missing artifact.
Never reset, clean or discard work to make replacement easier.

For an unconfirmed intent, follow [registration and fencing](direct-sessions.md#writer-registration-and-fencing):
only the owning Captain acts, and identity is the exact full nonce, not a display title. It
reruns `shift launch --captain ID --item ITEM` for the same writer ID and nonce only after
fresh full inventory proves no matching session or in-flight create. A lost registration
reply replays the staged credential; a lost confirmation reply replays the same native ID.
Otherwise retain the reservation and report the exact blocker. Withdraw an intent only
after proving launch never happened, or its session stopped.

## Uncertain result submission

Read `work status` before retrying. `work result --attempt ...` pins the attempt:
it fills stage/version from the current binding and refuses to submit to a different
attempt after a lost response. If the stage advanced, continue that stage rather than
reposting the old result as new work. If the writer gets HTTP 401, stop; its binding may
have ended on completion, withdrawal or replacement. The Captain/owner checks the API
timeline and final output with its own credential. Do not print the credential file or
launch a second writer to repair an ambiguous response.

## Contention recovery

A 503 is not a stopped writer, a successful mutation, or proof that a timed-out request
was never accepted. Keep the same writer and allocations; retry with the original
attempt, expected version and idempotency key after reading current state. Progress and
heartbeats are safe to repeat; never fabricate a successful capacity acquisition. A
known stop or 401 still ends the writer's authority. See
[transaction guidance](development.md#route-permissions-and-transactions).

## Back up and restore SQLite

These are server-host-only admin subcommands of the verified `phalanx-server` package binary,
not runner operations. Use the existing server's environment and absolute `PHALANX_DB`. Backup runs while the server is up; both commands
validate copies and refuse to overwrite existing files.

For a package regression, [roll back the package](deployment.md#standing-authority-for-compatible-upgrades)
on the same current database, not the snapshot-restore procedure below.
Never use `phalanx-server initialize` for recovery; it is only for a new empty installation.

```powershell
& "C:\packages\reviewed\phalanx-server.exe" backup C:\muster\backups\phalanx-01.sqlite3
```

Restore is an operator recovery window, not a writer action. Account for live sessions
and external effects with their owners first. Stop the server and its supervisor, choose a fresh database path in an existing directory, restore
there and verify `/health` and authenticated identity after restart. A backup may predate
writer registrations, replies or GitHub effects; reconcile them before resuming dispatch.
Keep the old database until verification and record the new path privately.

```powershell
$env:PHALANX_DB = "C:\muster\db\restored.sqlite3"
& "C:\packages\reviewed\phalanx-server.exe" restore C:\muster\backups\phalanx-01.sqlite3
```

Restart with the recorded supervisor and restored path; never start a second API. See
[deployment and recovery boundaries](architecture.md#deployment-and-recovery-boundaries).

## PostgreSQL recovery

Production Cloud SQL uses managed backups; restoring one is a destructive owner decision
(see [deployment](deployment.md#automatic-cloud-run-deployment)). Local PostgreSQL import,
backup and restore follow the
[offline recovery procedure](../server/internal/postgres/README.md#offline-recovery).

An API/process crash does not itself call for restore. Restart against the same
compatible database and reconcile original receipts and current state; a lost COMMIT
acknowledgement remains unknown, not failed.
