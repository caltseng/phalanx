# Windows API supervision (operator summary)

`deploy supervise` is an opt-in foreground API action for an **existing** scheduled
task. It runs Go HTTP in a contained process tree and records ownership so
`deploy stop` can stop exactly that task. It never registers, edits or starts tasks
and cannot adopt an already-running, uninstrumented API tree. Proof and receipt
semantics live in `phalanx/windows_supervisor.py`.

```powershell
python -P -m phalanx deploy supervise --config D:\muster\deployment.json `
  --task '\ExistingApiTask' --record-dir D:\muster\private\api-generations `
  --go-binary D:\packages\reviewed\phalanx-server.exe

python -P -m phalanx deploy stop --config D:\muster\deployment.json `
  --task '\ExistingApiTask' --record-dir D:\muster\private\api-generations `
  --receipt D:\muster\private\stop-01.json
```

Use the installed, pinned interpreter/package; [package selection](configuration.md#http-package-selection)
applies unchanged. Rollback follows the
[upgrade procedure](deployment.md#standing-authority-for-compatible-upgrades).

### Restartable generation records

Use `--record-dir` (an existing, empty, operator-private directory) for automatic
restart: each start appends a new generation record only after proving the previous
generation quiescent and the task unchanged. `--record <file>` is single-invocation
evidence; once the file exists, retries fail closed. Records and receipts are
private; never publish them.

Stop disables the exact owned task, then hard-stops it (no clean-drain guarantee).
The task **stays disabled**; re-enable it to restart. Reconcile interrupted requests
by their original keys; `transport-unknown` is neither success nor failure.

## Bootstrap and recovery boundary

- First adoption needs a separately reviewed quiescence proof for the old API tree
  plus current-data, backup and rollback gates. Do not kill processes, reboot shared
  hosts or invent permission to get one.
- **Never delete, edit, renumber or reuse records or receipts** to make a start
  succeed. A refused start changed nothing: resolve the named cause (running
  predecessor, occupied listener/lock, changed task, unexpected contents).
- After an authorized task change, or when migrating from `--record`, point the
  action at a **new empty** directory once quiescence is verified.
- Restart on the current database; never restore an old database over active work or
  run a second API. Follow the
  [deployment gates](deployment.md#standing-authority-for-compatible-upgrades).
- There is no default stop deadline. If stop cannot complete, preserve evidence, do
  not start a replacement, and ask for the needed policy change.
