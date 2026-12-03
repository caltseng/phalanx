# Opt-in Windows foreground API ownership and stop receipts

`deploy supervise` is an explicit, foreground replacement for the API action
**within the same existing logical task**, not a second service, watchdog or task.
It never registers, edits, enables or starts a task; its only task mutation is
the [stop-time disable](#trigger-coordination) of the exact owned task. It does not adopt
an already-running process tree. The existing uninstrumented `cmd -> Python ->
Go` installation is **unsupported by this stop path** until its owner establishes
a separate trusted bootstrap boundary. A PID/CIM snapshot or retroactive Job
assignment cannot prove descendants hidden by an already-exited intermediate
parent. Root exit alone is not full-tree exclusion.

Current packages run only Go HTTP. `--go-binary` overrides saved `server.go_binary`
without rewriting configuration. An omitted override remains omitted in the child
command, preserving that deployment precedence; a missing package fails visibly.
`deploy stop` operates on its verified retained ownership, not package selection.

After the reviewed bootstrap/preparation gates below, the owner can explicitly
configure the same task's foreground API action, retaining its security, principal,
settings, triggers, working directory and existing deployment configuration:

```powershell
python -P -m phalanx deploy supervise --config D:\muster\deployment.json `
  --task '\ExistingApiTask' --record-dir D:\muster\private\api-generations `
  --go-binary D:\packages\reviewed\phalanx-server.exe
```

### Restartable generation records

`--record-dir` names an **existing** absolute operator-private directory (create it
and set its private ACL before configuring the action; the supervisor never creates
it). Each supervisor holds that directory's exclusive `supervisor.lock` for its whole
life, so a Parallel or IgnoreNew trigger, or a manual second run, refuses before task
inspection while another supervisor is alive. Windows releases the lock when the
holder exits or crashes.

Each start allocates the next contiguous `generation-NNNNNNNN.json` record, which
records its `predecessor`. Records are never deleted, replaced or reused: a racing
allocator loses the exclusive link and fails closed. Before allocating, the supervisor
must **prove the newest predecessor quiescent**:

- its supervisor and API root are retired by native PID **and** creation FILETIME
  (an exited process or a reused PID with a different creation time); an alive or
  unqueryable identity (for example access denied) refuses, unless the record's
  boot-relative `uptime_ms` (monotonic `GetTickCount64`, not the wall clock) exceeds
  current uptime, which proves a reboot ended both, even when their PIDs now belong to
  processes this account cannot open;
- the task is enabled, and its definition, security and action hashes equal the
  predecessor's. The only tolerated difference is the serialization of the task-level
  `Settings/Enabled` flag after a stop-time disable and operator re-enable (an
  enable-flag-normalized definition hash must still match exactly);
- the configured listener is free and the shared service lock can be acquired;
- the record matches this deployment's configuration, storage, backend identity and port.

So the unchanged task action restarts automatically after a proven-clean crash, logon
or reboot (on its next trigger, such as the 5-minute schedule), without a hand-minted
path. Each generation gets a new kill-on-close Job: a crashed supervisor's Job closes
and terminates its tree. A crash between launch and record write leaves no new record;
the next start reuses that number only after the listener and shared-lock checks prove
the earlier tree gone.

These fail closed with the directory untouched and no API launched: any unexpected
entry (other files, subdirectories, links), a numbering gap, a malformed or foreign
predecessor, a changed task definition/principal/action/security, a disabled task, an
alive or unprovable predecessor, an occupied listener/lock, or a held directory lock.
Preserve the evidence and follow the [recovery boundary](#bootstrap-and-recovery-boundary).
Residual: another process holding a duplicated handle to the crashed generation's Job
would keep its tree alive; only the listener and shared-lock checks detect that tree.
Hibernate or fast-startup resume does not reset uptime, so a reused, unopenable PID
after such a resume still refuses and needs the recovery boundary.

### Single-invocation records

`--record` (mutually exclusive with `--record-dir`) remains single-invocation
evidence, **not a persistent service locator**.
The path must be unused for that invocation. Any existing file, including
malformed or empty evidence, refuses launch before task inspection or Job launch;
repeated retries leave its bytes untouched. A relative path is separately rejected.
A task action with one fixed `--record` path therefore cannot provide automatic
recovery after that file exists, even if the API crashes: unchanged scheduled
retries fail closed. Do not delete or reuse the old marker to make retries work;
use `--record-dir` for automatic restart.
See the [operator recovery boundary](#bootstrap-and-recovery-boundary).

Use the installed, pinned interpreter/package, not an incidental checkout import.
Package selection delegates unchanged to `deploy run`: `--go-binary` overrides
saved `server.go_binary`, with no fallback. Rollback uses a verified previous Go
package on compatible current data through the same supervisor, following the
[release procedure](go-server-release.md#current-data-go-rollback).
The action must be a single absolute executable
action in the supervisor's proven native ancestor chain, with exactly one running
instance. Asynchronous shells which exit before that association is captured are
not a supported launch contract. The task engine is an association check only;
it is never a termination target. Missing/ambiguous task instances, changed
definitions/security, unavailable active identities and an occupied listener/shared
lock refuse launch or stop. The fenced lock follows the configured backend: SQLite
uses its existing database and `<database>.service.lock`; explicit PostgreSQL uses
`deployment.json.service.lock`, held by the supervised `deploy run` child. The record
stores the `storage` selection and a hash of that identity, never the DSN; stop
refuses a changed backend.

The supervisor creates one **unnamed** Windows Job, with kill-on-close and no
breakaway flags. It creates its API root suspended, assigns it before resuming
any thread and retains the original native root/ancestor/engine handles. Ordinary
`CreateProcess` descendants remain contained even when the root exits first.
The supported Phalanx API launch does not delegate creation through WMI, remote
brokers or other out-of-Job process creators. Such launchers require a separate
reviewed ownership contract; do not assume Windows Job inheritance covers them.
No API/drain/admission/busy/resource timeout, server route or capacity setting
changes.

An authorized operator explicitly stops that exact recorded task/owner:

```powershell
python -P -m phalanx deploy stop --config D:\muster\deployment.json `
  --task '\ExistingApiTask' --record-dir D:\muster\private\api-generations `
  --receipt D:\muster\private\stop-20261127-01.json
```

With `--record-dir`, stop targets the newest generation record (reported as the
receipt's `generation`); with `--record` it targets that exact file.

The record and receipt require operator-private directories/ACLs; do not publish
production copies. The record is a handle-coordinate handoff from the currently
running supervisor, not a transferable stop authorization. The controller verifies
the native supervisor creation identity and task definition/security/instance,
duplicates the supervisor's **original kernel Job and process handles**, then checks
every captured active identity. It never opens a Job by name or terminates a PID.
Native creation FILETIME is retained exactly; CIM's microsecond representation may
differ by at most 10 ticks, never an arbitrary time window. Original-handle exit
proves only that original process exited and never authorizes acting on a reused PID.

Ownership records and stop receipts become visible only as complete JSON: the writer
flushes and closes an exclusively created temporary file in the same private directory,
then atomically links it to the new final path without replacing any existing record.
Write, publication and temporary cleanup failures propagate; the final path stays absent
or complete. An interrupted writer may leave its private temporary file, which is not an
ownership record or stop receipt. Cleanup never removes a final record or another writer's file.

Stop uses the exact running task instance's `Stop()` plus its original owned Job.
It is a **hard stop, not a clean-drain guarantee**. The receipt always identifies
interrupted caller outcomes as `transport-unknown`; reconcile requests/jobs on
current data using their original keys and status. An unreceived response is
neither an invented acceptance nor proof of failure.

### Trigger coordination

A task trigger (schedule, logon, retry or on-demand run) firing during stop could
otherwise start a new, unowned instance between the instance `Stop()` and the
exclusion checks. Stop therefore **disables the exact owned task before stopping
its instance**; a disabled task cannot launch, and disabling does not end the
running instance. The order is fixed: verify the recorded definition, security
and instance; re-verify immediately before mutation; set only the task's
`Settings/Enabled` flag to false; re-verify that the result differs from the
recorded definition only by that flag with the same security and instance; then
stop the instance and Job; then prove exclusion and that the task is **still
disabled with exactly that definition and security**.

The only accepted divergence from the recorded definition is that single flag
(`task_match: "disabled-original"`), so an operator may disable the exact task
first, and a rerun after a stop that failed before instance termination resumes
safely. Any other definition, trigger, action, principal or security edit, a
replaced or additional instance, or a re-enable after disable refuses stop or
fails its exclusion with a visible receipt. The disable is not rolled back on
failure: leaving the task disabled is the fail-safe state. A rerun after the
original instance already stopped remains unsupported because its handles are gone.

After a successful stop the task **remains disabled**, so an intentional stop stays
stopped across every trigger. Restart is the authorized operator's explicit re-enable
of the same logical task: with `--record-dir` the unchanged action then allocates the
next generation; with `--record` it also needs a new unused path (see
[recovery](#bootstrap-and-recovery-boundary)). Nothing re-enables it automatically.

The JSON receipt includes `stopped`, `task_match`, `task_disabled`, the disabled
task proof, task definition/security/action hashes and
instance, per-node native FILETIME and expected/observed field diagnostics, original-
handle exit, Job emptiness, task/listener exclusion, shared-lock acquisition/release,
unknown-outcome recovery and any failure. Executable/argument/provider-error fields
are hashed or unavailable, never raw command lines, task XML or credentials.
`stopped: true` requires every proof **and successful handle cleanup**. Listener
and lock checks are exclusion evidence, not process-selection authority. A receipt
proves that observation and the task's disabled state at that time, not that an
operator or other actor cannot later re-enable or run it.

There is **no approved default API/task stop deadline**. Git's five-second cleanup
limit is unrelated and is not borrowed. Native completion and supervisor calls
can remain pending; there is no avoidance sleep, deadline extension or automatic
force escalation. If completion cannot be established under the operator's
existing policy, preserve the original record/evidence, do not start a replacement,
and ask a focused requirement question identifying the minimum required policy
or budget change. A failed/interrupted controller may have already stopped part
or all of the tree; its failure receipt is not a stopped claim. A stale record
cannot recover lost native ownership or authorize a new task instance.

## Bootstrap and recovery boundary

Before first adoption, the authorized service owner must provide a separately
reviewed, positively verified quiescence boundary for the old API generation,
together with NEW current-data/backup/compatible-rollback gates and outage
notification. This tool cannot manufacture that boundary for the current
uninstrumented tree. Absence of one task root, listener or lock alone is insufficient,
and a future-only wrapper is not a production recovery cure. If that proof requires
an initial quiescence action outside existing authority, stop and obtain the exact
scope/precondition decision; do not prescribe a shared-host reboot, kill unrelated
processes or invent permission. Preserve task security/settings and all prior
negative operational evidence; the historical mismatched node/field/cause remains
**UNKNOWN**.

After a fully proven stop, preserve the prior ownership records and stop receipt
privately at their original paths. With `--record-dir`, the next start of the **same
logical task** needs only the operator's explicit re-enable of the task which stop left
disabled. With `--record`, the authorized operator must also explicitly select
a new unused absolute per-run path in an operator-private directory, retaining the
pinned package, configuration, security and settings; this is not permission for a
writer to edit the task action.
Do not delete, overwrite or reuse old evidence. Restart on the evolved current
database and retained credentials/configuration. Replay accepted and transport-unknown original keys,
verify unchanged durable identities/settings/Building/Total and fresh reconciler
continuity. Never restore an old database over active work or run a second API.
The reconciler, clients, native writers and schedules remain untouched. Follow
the [deployment gates](deployment.md#standing-authority-for-compatible-upgrades).

When `--record-dir` refuses a start, it changed nothing. Preserve the directory and
resolve the named cause: wait for or stop the still-running predecessor; investigate
an unprovable or occupied listener/lock; or, after an authorized task definition,
principal, action or security change, or unexpected/gapped/malformed contents,
re-establish ownership by pointing the action at a **new empty** operator-private
directory once quiescence is positively verified. Never edit, renumber or delete
generation records to make a start succeed.

**Migrating from a `--record` action.** After a fully proven `deploy stop` of the
running generation (which leaves the task disabled), the authorized operator changes
the action's `--record <file>` argument once to `--record-dir <new existing empty
private directory>`, keeping every other setting, then re-enables the task. That edit
changes the definition, which is why it starts from an empty directory. The old record
and receipt remain preserved evidence.

There is no alias or discovery outside the configured directory. Never infer
termination authority from a PID, process name, port or empty listener.
This recovery guidance does not solve the unresolved native SQLite
access-violation crash; it only lets a proven-clean crash restart.

## Synthetic evidence boundary

`tests/test_windows_supervisor.py` exercises native ownership/negative/cleanup
cases. The existing isolated Windows CI job additionally runs
`tests/windows_supervisor_rehearsal.py`, with an explicit isolation environment
marker. It registers only unique disposable fixture tasks, exercises real
cmd-root-before-deploy/Go exit, stop/exclusion and accepted/unknown replay after
re-enable restart on evolved synthetic data, a crash restart of the same
`--record-dir` action, and preserves an unrelated task. Missing
Windows/Task Scheduler isolation is an explicit environment gap, not a skipped
PASS. Synthetic PASS does not authorize or explain production recovery. Qualified
independent approval of the exact final source head and required CI remain
mandatory before normal guarded merge; production reuse remains operator-only.
