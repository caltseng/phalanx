# Direct path: Captain and reconciler

On the direct path, a Captain chat launches native worker sessions that post their own results, and a reconciler observes GitHub. The design is in [Direct sessions](direct-sessions.md). Set up the server and tokens first as in [Install Phalanx](install.md).

## Run the GitHub reconciler

The reconciler observes mapped open items, owner merges of ready PRs and recent
deployments, and reconciles [source issues](work-items.md#source-issue-closure).
It posts timestamped observations through the API, not directly to storage.
Provider failures back off without blocking unrelated work.
It reloads a complete, validated repository map at the start of each pass. A missing
repository mapping is reported once per active missing-map set with the config path and
repair action; mapped repositories keep reconciling. Invalid config leaves the last valid
map in service. Changes to other reconciler settings require a safe operator-controlled
restart.

The server derives flags from the latest observation of each open execution: `head_drift`, `pr_closed`, `merge_conflict`, `wrong_base` (the PR's base isn't the item's target branch), `checks_failed`, `review_feedback`, `unpublished_branch_merged` (item branch reachable from its base with no PR) and `pre_pr_checks_failed`. An observation older than 15 minutes keeps its flags, marked with when it was seen, and adds `observation_stale`. While the observed head differs from the execution's recorded candidate, only `head_drift` reports it: `merge_conflict`, `checks_failed` and `pre_pr_checks_failed` describe that superseded head, so they wait for an observation of the candidate. Each reconciler with no heartbeat for 15 minutes raises its own `reconciler_stale`. An incomplete GitHub read posts nothing, so earlier flags stand, and backs that repository off until a later pass.

```text
python -m phalanx reconcile --config reconciler.json --state C:\phalanx-reconciler
# macOS/Linux:
python -m phalanx reconcile --config reconciler.json --state /srv/phalanx-reconciler
```

It needs `PHALANX_RUNNER_TOKEN` and `PHALANX_GITHUB_TOKEN`, and a minimal
[reconciler configuration](configuration.md#reconciler-config) with `base_url`,
`reconciler_id`, `repositories` (checkout and `base_branch`), optional `validation_policy`
and optional `notify_command`. It never reads an execution-runner config.

- With a validation policy, it reports each open PR's configured GitHub checks and runs the trusted local checks once per PR head, one at a time, in a scratch worktree under `--state`, heartbeating while they run. Results go to their own `local-checks` route, so they never re-assert an older PR snapshot. Failures raise a flag; they never gate the item.
- Only one reconciler can use a `--state` directory at a time.
- A checkout whose configured `origin` URL isn't the registered remote is refused.
- Owner-notify flags go once each to `notify_command`.
- Each pass prints one JSON line; `--once` runs one pass and exits nonzero on any error.

For an existing installation, use the [service-owner adoption procedure](deployment.md#existing-installations),
preserving reconciler identity, scratch path, credentials and active writers.

For repositories that deploy from their base branch, an optional `post_merge_check` mapping
observes the deployment; its behavior is in [direct-session reconciliation](direct-sessions.md#github-reconciliation).

## Captain resource hygiene

The existing Captain wake also drives [resource hygiene and stale-preview
cleanup](../phalanx/prompts/captain.md#resource-hygiene-and-stale-previews), which owns
its policy. It uses native host tools; no background process killer or scheduler is
installed. Unsupported inspection or disposal is an explicit skip, never permission for
process-name termination.

## Periodic GitHub issue scouting

Scouting starts **disabled**; the [spec](../SPEC.md#work-items-and-repositories) defines
its contract. Enable it only once the server and Captain client support it.

On the Captain's host, keep `PHALANX_GITHUB_TOKEN` in the private environment with read
access to the selected repositories, authenticated as the configured author (each page
verifies GitHub `/user`). Inspect `GET /v1/issue-scout`, then owner-authenticated
`PUT /v1/issue-scout/settings` with the returned `settings.revision`:

```json
{
  "expected_revision": 0,
  "enabled": true,
  "cadence_minutes": 60,
  "author_login": "your-explicit-github-login",
  "author_id": 12345
}
```

Use the actual authenticated login and numeric ID. Afterwards, Scribe's **Settings > GitHub
issue scout frequency** changes only the cadence. Scheduled Captain wakes run the passes;
there is no separate scout session or **Run now**.

Each wake advances as many pages as fit in a 90-second budget, finishing its current page
before yielding. The next wake resumes the durable cursor without waiting for the next
pass to become due. Wake output marks an unfinished pass `overdue` once it reaches the
configured cadence since starting, and `last_completed_at` keeps the last successful
completion time visible while a newer pass runs or retries.

To avoid duplicates, add issue URLs to historical goal/context links before the first
sighting. Other-author issues appear in Scribe **Needs you** for approval or decline.

### Scope: registry default and explicit overrides

Omitted or `null` `repositories` selects **registry** mode (also the unconfigured
default): all registered github.com repositories. A non-empty list of registered IDs
selects **explicit** mode; new registrations never widen it. `GET /v1/issue-scout`
reports `scope.mode` and `scope.repositories`, reflecting the running pass's snapshot.
New registry entries join the next pass without shifting its predecessor's cursor.

Both modes require a live active Captain with a verified checkout mapping. Registry
mode additionally honors the charter's `repositories` restriction when set. The owner's
explicit list authorizes Scout intake outside the charter snapshot, not wider charter,
pickup, dispatch, or credential authority.

Scout yields with `blocked_reason` to another eligible Captain or skips uncovered
repositories without stalling. See `coverage.uncovered` and its `resume_trigger`, and
`uncovered` in `last_pass.counts_json`. Verify the mapping and refresh the pickup
heartbeat for coverage on the next pass.

**Changing scope.** Wait until `GET /v1/issue-scout` shows no running pass
(`last_pass.completed_at` is set) to avoid restarting the scan. Use the owner
settings `PUT` with the current `settings.revision`; preserve cadence, enabled state,
and verified login/ID. Let the existing schedule run; don't launch a second Scout.
Verify the expected `scope.mode`, that `scope.repositories` retains prior coverage,
and that the next `last_pass.state` is `completed` with no unexpected `uncovered` count.

**Restoring explicit coverage after a rollout.** Keep the list unchanged until the
authorized operator [adopts the reviewed build](deployment.md#standing-authority-for-compatible-upgrades).
Confirm a ready mapping in the latest live pickup heartbeat, then append only the
authorized repository. Verify it is absent from `coverage.uncovered`. To roll back,
restore the prior explicit list with a fresh settings revision.

**Moving to registry mode.** Set `"repositories": null`. Confirm `coverage.uncovered`
is empty or lists only repositories you intend to cover next.

## Run a Captain on the direct path

A Captain is an agent chat in any runtime that can start visible sessions. It launches one native worker session per item, registers it as the item's writer and coordinates it. It never does item work. The worker posts its own stage results with `phx work`, and the reconciler observes GitHub.

The Captain's commands are `python -m phalanx shift ...`. They need `PHALANX_RUNNER_TOKEN` and a shift config, passed with `--config` (before or after the action) or set in `PHALANX_SHIFT_CONFIG`. Alternatively, the [per-user muster locator](configuration.md#direct-muster-discovery-and-status) derives `shift.json`, `charter.toml`, `reconciler.json` and `private.env` from an existing muster directory (`--home`, then `PHALANX_HOME`, then `~/.phalanx/muster.json`). With that layout, `shift status`, `reconcile` and `muster status` need no explicit config paths. Discovery/status never initialize or migrate state.

Captain start, heartbeat and launch check registered mappings against current Git state.

Example shift config:

```json
{
  "base_url": "http://127.0.0.1:8000",
  "runtime": "copilot-app",
  "charter": "C:\\phalanx\\charter\\charter.toml",
  "worktrees": "C:\\phalanx\\direct\\worktrees",
  "session_workspace": "<runtime workspace ID for the worktrees folder>",
  "work_command": "python -m phalanx work",
  "shift_command": "python -m phalanx shift --config C:\\phalanx\\shift.json",
  "repositories": {
    "phalanx-pilot-py": {
      "checkout": "C:\\phalanx\\checkouts\\phalanx-pilot-py",
      "base_branch": "main",
      "checks_environment": "& \"C:\\phalanx\\checks\\phalanx-pilot-py\\Scripts\\python.exe\""
    }
  }
}
```

macOS/Linux use POSIX paths, like `/srv/phalanx/shift.json` and
`/srv/phalanx/checks/phalanx-pilot-py/bin/python`.

- `repositories` maps registered IDs to verified checkouts and base branches, as in the reconciler config.
- Each repository may also set `checks_environment`, a non-empty string naming its prepared checks interpreter or command prefix, with any quoting or shell syntax the writer needs. Use an absolute interpreter path or a prefix that runs from the item's worktree (for example `uv run --no-sync python` in a prepared environment). Writers append check arguments. This is separate from `work_command`: it supplies check dependencies, not the Phalanx CLI.
- `worktrees` is the root for item worktrees, separate from reconciler scratch worktrees.
- `work_command` is how a worker session runs `phx work` from its worktree. Default: `python -m phalanx work`.
- `shift_command` is the concrete `phx shift` command, including its config and anything that loads the runner token, which `shift handoff` names in the successor's kickoff. Default: `python -m phalanx shift --config <this config's path>`.
- `session_workspace` is the runtime's workspace for the `worktrees` folder, where every worker session opens. Phalanx treats it as an opaque string; `codex`/`claude-code` don't need it. See [Runtime capabilities](#runtime-capabilities) for what to use in each runtime.
- Optional `codex_app_server` and `claude_code`/`claude_code_terminal` configure the [Codex](codex-launch.md) and [Claude Code](claude-code.md) launchers.
- Optional `pr_footer_url` (`http(s)`) overrides the PR footer link, default `https://github.com/caltseng/phalanx`.

For `copilot-app`/`codex`/`claude-code`, `shift start` records a UUID native session reference as
`ghapp://sessions/<UUID>`, `codex://threads/<UUID>` or `claude-code://sessions/<UUID>` so Scribe can link supported apps;
other references are preserved. The server never opens an app or starts a conversation.

After an explicit native session lookup, a heartbeat may report
`--session-availability ID present|missing|deleted` alongside its `--session ID NAME`.
Scribe disables known missing/deleted links and labels others last reported or unverified.
Never infer missing/deleted from an incomplete listing or writer termination, and keep an
unavailable entry in later inventories until native inspection supersedes it.

`shift launch` puts the repository's exact `checks_environment` and the **current
execution's** `state.target` in the writer kickoff. Without an environment, the kickoff
says it is not configured; the [worker prompt](../phalanx/prompts/worker.md) covers the rest.

### Read-only Captain workspace

Deploy the updated API before adopting the updated Captain CLI and prompts. Give a Captain
whose runtime cannot write the configured worktrees a separate shift config with
`"workspace_read_only": true`. Use that config in its scheduled wake and all of its shift
commands. This is a restriction, not a way to grant or detect filesystem access. Keep the
existing verified checkout mappings, native trust observations and Scout credentials. The
Captain can heartbeat, run Scout with its existing scope and reconcile visible state without
writing launch observations, refreshing prepared checks, or preparing item worktrees. Once
advertised, read-only status stays on that registration; moving to a writable placement needs
a new native Captain registration.

Dispatch uses the shared queue. Configure a separate, natively authorized writable Captain
with its own registration, wake schedule, applicable charter and normal runner credentials.
It needs runtime permission to write the managed worktree root and necessary Git metadata,
and to create and inspect native writer sessions. The read-only Captain can notify an
eligible peer using its verified native binding; the peer rechecks its own authority and
capacity and uses its normal launch and full-nonce reconciliation. A wake hint is not a
reservation or a credential handoff. If no eligible writable Captain exists, the queue
reports the blocker and retains the items. This repository cannot grant the runtime's
workspace or native-session permissions; the operator must provision the writable placement.
Cleanup stays with the native creator (or documented retirement handling). If an owner cannot
run the preservation check, leave the session and worktree intact.

Verify adoption with a scheduled read-only wake: confirm Scout status/cursor advances when due,
the Captain reports `workspace_blocker`, and no local launch observation or prepared checks
are written. Confirm a queued item names only authorized writable Captains for pickup, and
that a writable Captain can reserve and confirm it normally. If an actual launch is
interrupted, use the normal exact-nonce recovery; do not start a duplicate as a test.

### Prepared checks environments

Keep each repository's prepared checks environment outside item worktrees and record its
exact interpreter or command prefix in the shift mapping. Windows npm/Playwright checks use a private
`checks.ps1` shim delegating to the tracked [`scripts/checks.ps1`](../scripts/checks.ps1):

```powershell
& "C:\muster\phalanx\scripts\checks.ps1" -EnvironmentRoot $PSScriptRoot @args
exit $global:LASTEXITCODE
```

Arguments like `node -e` and exit codes pass through unchanged. PowerShell drops a bare
`--`; quote it (`'--'`).

```json
{"checks_environment": "& \"C:\\muster\\envs\\example\\checks.ps1\""}
```

Writers run it from their item worktree, e.g. `& "C:\muster\envs\example\checks.ps1" npm run ci`.
macOS/Linux use a POSIX prefix such as `/srv/muster/envs/example/run npm run ci`.

The tracked wrapper copies dependencies into a temporary worktree `node_modules`. It
unlinks a recognized legacy prepared junction without touching its target and refuses
to replace other dependencies. Operators must replace junction-creating shims and
retire prepared junctions while checks are idle. Never run `npm ci` or `npm install`
in a prepared-env worktree.

The [Captain wake automatically refreshes managed npm environments](npm-provisioning.md#prepared-checks-refresh),
including [Heartbeat's reviewed prebuilds](npm-provisioning.md#heartbeat-on-windows-x64) and an optional
[reviewed branch lockfile](npm-provisioning.md#a-reviewed-branch-lockfile). Writers use CI while their local environment is stale.

For the pilot repositories, see [pinned checks setup on Windows x64](install.md#pilot-checks-on-windows-x64).

### Captain and delegated intake

[`shift prompt intake`](../phalanx/prompts/intake.md) is the canonical policy for
direct owner requests, same-tool pickup and shared-queue fallback. Use
`phx shift current --session-ref REF` for an exact provider-scoped Captain lookup; direct
owner-authenticated `phx intake --key KEY` does not require a Captain lookup. Delegated relays use
`shift intake`, a local Captain client workflow, not a server role or provenance verifier,
under a narrow charter delegation. When a relay cannot establish authority, the intake policy
also describes the originating session's own authenticated intake as a fallback:

```toml
[[intake_delegations]]
session_ref = "<exact provider-scoped native coordinator reference>"
scope = "Queue requested implementation work; no service, trust or credential changes"
repositories = ["phalanx-pilot-py"]
targets = ["checked_in"]
publication_modes = ["ready"]
target_branches = ["main"]
```

All six fields are required; lists are nonempty, repositories must be in the charter, and
each canonical `session_ref` must be unique. Bare native UUIDs for a known configured runtime
are canonicalized as for Captain registration. No wildcards or implicit peer trust.
Removing an entry revokes it for later invocations without cancelling admitted work.

The Captain saves a private `/v1/items` JSON payload and runs, with owner **and** runner
credentials:

```text
phx shift intake --captain CAPTAIN --captain-session REF --source-session SOURCE --request-id REQUEST --file payload.json
```

A missing `--captain-session` retains global uniqueness for runtimes without a supported
scoped binding. It is the receiving Captain's verified native reference, not the sender's.
A missing target defaults to `checked_in`; an omitted branch is checked against and pinned
to the repository mapping's base. The receipt key hashes source and request ID, independent
of Captain or charter revision; changed content under the same identity conflicts. The
returned `charter_revision` is the current scope evaluation. `--existing-item ITEM` reconciles
already-admitted work read-only (`reused_existing_item: true`, no new receipt key), preserving
its writer, attempt, capacity and execution.

### Charter

The charter is the Captain's standing authority. It is a TOML file on the runner host, outside every checkout, worktree and Git repository, so workers can't edit it:

```toml
goal = "Deliver the queued phalanx-pilot-py items"
repositories = ["phalanx-pilot-py"]
allowed_actions = ["launch, confirm, replace and withdraw writer sessions", "answer routine questions", "coordinate delivery through each current target, including checked_in merges under repository rules"]
escalate = ["scope changes", "destructive actions", "missing credentials or authority"]
stop_when = ["the owner ends the pilot"]
notes = "Own progress and outcomes on each scheduled wake and material work event: assess evidence, proactively unblock within existing authority, and verify the effect."

[shift]
max_hours = 24
```

Interpret charter authority under the [Captain workflow](../phalanx/prompts/captain.md#authority-and-shift-lifetime)
and execution delivery under the [worker policy](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).

`shift charter` validates the file and returns its SHA-256 revision; each heartbeat
re-reads it. `[shift]` accepts only a positive integer `max_hours`; other keys fail validation. Configure persisted Building/Total
limits through Scribe or the owner dispatch settings API. See [dispatch settings](../SPEC.md#settings-and-dispatch-gates)
and [writer capacity operations](writer-operations.md). Capacity exhaustion is a normal wait,
not authority to raise limits, stop writers or infer Building from spare Total.

For charter-required independent final-head review, `shift launch` accepts
`--independent-final-head-review --charter-revision <validated SHA-256>`. It refuses a
missing or changed revision before preparing/registering the writer, and returns
`writer_authority` with the charter revision, repository and required review constraint
in both JSON and kickoff. PR writer registration also records the requirement on the
execution; subsequent launches cannot drop it by omission. The Captain projects applicable requirements from current
validated authority; the client does not semantically parse free-form historical notes.
It copies neither full notes nor `allowed_actions`. Omission is `unspecified`, not
an approval or waiver. See the [writer authority contract](../phalanx/prompts/worker.md#current-writer-review-authority)
and [Captain launch procedure](../phalanx/prompts/captain.md#every-wake).

### Captain shifts and handoff

The [Captain prompt](../phalanx/prompts/captain.md) owns lifetime, wakes, outage recovery,
progress assessment, cleanup and succession. The [keeper prompt](../phalanx/prompts/keeper.md)
owns recovery startup. Print them with `shift prompt captain` / `shift prompt keeper`.
Pilot reports and decisions are historical evidence, not alternative operating policy.

Server contracts: Captain states advance `active -> ending -> ended`; `ending_at` is set
once. Fifteen minutes without heartbeat, or thirty minutes in `ending`, is stale; a declared
`next_wake_seconds` (≤7200 s; 300 with open writers) extends that to the wake plus ten minutes.
Reinforcement stores the greatest acknowledged 90-minute interval; non-wake heartbeats do
not consume it. The [execution warning](../SPEC.md#execution-status-and-recovery) is a
separate read-time projection. See [deployment adoption](deployment.md#standing-authority-for-compatible-upgrades)
for installed-source and instruction-receipt evidence.

### Commands

`python -m phalanx shift --help` (and `shift <command> --help`) lists every command and
flag. A Captain's core loop is `shift start` once, then on each wake `shift wake`,
`shift launch` plus `shift writer` to confirm each new worker session, and `shift handoff`
at shift end; the [Captain prompt](../phalanx/prompts/captain.md) owns when to run the rest.
`shift wake` reads open work and flags again after the heartbeat and scouting, so newly
admitted work can be picked up immediately.
`phx shift prompt context` gives the compaction checkpoint rule.

### Intake routing and charter lanes

Intake defaults to `checked_in`; explicit ready-only and report targets are preserved.
Registered repositories enter normal owner pickup once a live runner is ready.
Only delegated or other charter-scoped operations retain separate charter limits.

Start and heartbeat publish runner readiness in `pickup.repositories`, separately from
`charter_repositories`. `shift status --captain ID` lists urgent/normal/low FIFO
`pickup_candidates`. Status, launch, Scribe and the operator API share the unbound
execution's `pickup` decision and `wait_reason`.

Lane order and mutual exclusion belong to the charter and the Captain's selection, not a
server setting. The Captain records `held` actions for deliberately deferred runnable work as
the [Captain workflow](../phalanx/prompts/captain.md#every-wake) describes; a hold explains
the board wait and suppresses dispatch-overdue warnings but never reserves capacity.
Dependencies, dispatch pause, retry, Building/Total capacity and PR-rework preference remain
authoritative waits. Eligible work with free Building/Total raises `idle_capacity_with_queued_work`
immediately; `captain_idle_with_work` marks 60-minute dispatch overdue. Fill capacity via
[Captain workflow](../phalanx/prompts/captain.md#every-wake); capacity/pause use the 30-minute
`queue_backlogged` budget; scope, uninitialized authority and repository/trust blockers use
the 30-minute `pickup_blocked` flag with owner notification.

Resolve checkout blockers through [onboarding](install.md#onboard-a-repository-in-one-step).
Report native trust blocks with
`shift heartbeat --captain ID --repository-blocked REPOSITORY "owner approval needed: ..."`;
ordinary heartbeats retain it until native verification clears it with
`--repository-ready REPOSITORY`. Never grant trust on the owner's behalf.

### Creator-owned session cleanup

The runtime's session tools, not Phalanx, archive sessions. The canonical
[cleanup policy](../phalanx/prompts/cleanup.md#creator-owned-cleanup) defines eligibility,
including the narrowly scoped Copilot App completed-idle-writer exception to a separate native
end/stop. Idle alone, waiting, staleness or a trust block never proves a session finished.
`shift status` lists each Captain's `ended_writers` (including closed items) and
`cleanup_pending` count. Retirement automatically drains the rolling 100-writer window
against complete native inventory under the [retirement sweep](../phalanx/prompts/cleanup.md#retirement-sweep).
`shift retirement-batch` combines a fresh native inventory projection with exact backend
bindings and receipts; it selects work without archiving anything.
`shift archive-status --session ID --by NATIVE_CREATOR_ID` reads exact bindings and receipts
without repeating a preservation check or native action. Cleanup never removes Git worktrees.

Immediately before archiving, the creator runs `shift archive-check` with the writer's
`--item` (`--worktree` for a helper or Captain with a Git worktree; `--no-worktree` only after
runtime inspection confirms no Git worktree or persistent work). It fails closed unless the
session's work is preserved on origin and its worktree is clean; it changes only
remote-tracking refs. For a completed writer that retained an existing PR, the owned item worktree
can still be on its exact reserved branch. Preservation uses the recorded PR branch on origin,
not the local branch name, and does not touch any other worktree or local branch.
`can_archive: true` is preservation evidence, not authority: the
creator also verifies ownership, runtime authority and fresh native/Phalanx eligibility under
the cleanup policy. A passing check alone cannot authorize an archive.

Record each archive call's outcome with `shift archive-result`. Refused or uncertain archives
stay `refused`, are escalated once and keep the durable `orphan_session` flag until verified
archival; neither records nor flags change execution state. The
[cleanup policy](../phalanx/prompts/cleanup.md#creator-owned-cleanup) owns the procedure,
including cleanup-only wakes for ending Captains. A creator, including a keeper run, archives
its Captain only after a clean handoff; staleness alone is insufficient. The current Captain
inherits follow-through on unresolved predecessor cleanup, not native archive authority.
Use [the predecessor cleanup procedure](../phalanx/prompts/cleanup.md#predecessor-cleanup).

See [daily local maintenance](worktree-inventory.md) for resource sampling and receipts.

### Runtime capabilities

See [runtime capabilities](runtime-capabilities.md) for the native operations and fallbacks
in GitHub Copilot app, Codex app and Claude Code.

### In the GitHub Copilot app

This is one worked example of the shared workflow.

1. Start a new chat. Ask it to run `python -m phalanx shift prompt captain --config <shift config>` and follow the printed prompt. Its first wake registers it with `shift start --session-ref <its native session ID>`. Use the ID listed by the runtime's session tools, not an app project-session/workspace ID; confusing them produces an incorrect registration even if the command succeeds.
2. Have the Captain wake every 5 minutes (D5) with a session automation on its own chat (`save_session_automation`, interval `minutes`, `every_minutes` 5). Use the prompt "Wake: run `python -m phalanx shift wake --captain <your registered Captain ID> --config <shift config>`. Follow the returned instructions, status and fresh charter." Idle notifications from workers can wake the Captain sooner.
3. To launch a worker, the Captain runs `shift launch`, then creates one session with `create_session`:
   - `project_id` set to the returned `session_workspace`: the shift config's folder project for its `worktrees` folder. One project covers every item worktree, so the owner trusts it once. Registering each worktree as its own project would hold every launch on a trust prompt, and autopilot denies tools until it is answered;
   - `name` set to `session_name`, the server's redacted `writer_session_name` from the item response. Upgrade the server before using a client that expects this field;
   - kickoff `prompt` set to `launch_prompt`, with mode `autopilot`. It names the item worktree,
     full nonce and `kickoff_sha256`; the writer runs `work kickoff --sha256 <digest>` to print the
     exact `kickoff` staged in the worktree's Git directory, stopping on a digest or nonce mismatch.
     Create it from the Captain chat itself, never through an agent lacking `create_session`.

   It confirms the session with `shift writer --session-id <session ID>` and, when the
   runtime returns a link, `--session-url <that exact link>`; never construct a URL from an ID.
   Finish each reserve/create/confirm before reserving the next item, and recover interrupted
   launches by exact `session_identity.writer_nonce` as the
   [Captain workflow](../phalanx/prompts/captain.md#every-wake) describes; never create a
   second writer when inventory is incomplete.

4. Run the keeper (D8) as an app automation that starts a new session every 30 minutes (`save_workflow`, `cron_expression` `*/30 * * * *`, mode `autopilot`) with the prompt "Run `python -m phalanx shift prompt keeper` and follow it. `phx shift` means `python -m phalanx shift --config <shift config>`. Create the Captain session in project `<session_workspace>`." The [keeper prompt](../phalanx/prompts/keeper.md) decides whether to start a Captain; when it does, it uses `create_session` with that `project_id`, the name `phx captain keeper` and a 5-minute `schedule`, and retains a cleanup wake until that Captain hands off cleanly.
5. Only a session's creator may archive it: Captains clean up their writers and helpers, keeper runs their Captains, using [creator-owned cleanup](#creator-owned-session-cleanup).

### In Codex

1. Set the shift config's `runtime` to `codex`. `session_workspace` is optional: workers open
   by worktree path, so no Codex project is registered for the `worktrees` folder.
2. Start a thread in a project where the Captain can run `phx shift`. Ask it to run
   `python -m phalanx shift prompt captain --config <shift config>` and follow the printed prompt.
   Its first wake registers it with `shift start --session-ref <its thread ID>`.
3. Add a thread automation to the Captain's thread every 5 minutes with the same wake prompt as
   the Copilot example. Without idle notifications, that wake is how it notices worker changes.
4. To launch a worker, the Captain saves `shift launch`'s JSON outside the worktree and runs
   [`shift codex-thread --captain <ID> --launch <file>`](codex-launch.md), rerunning it after any
   interruption. Without the launcher, the owner starts a thread at the item worktree with the
   unchanged kickoff and returns the thread ID and first message. The Captain confirms
   it with `shift writer --session-id <thread ID>` only after that message contains the exact full
   `session_identity.writer_nonce`; until then it reserves nothing else. After a lost reply, ask
   the owner whether a thread with that nonce exists rather than assuming none does.
5. Run the keeper as a Codex automation every 30 minutes with the Copilot example's prompt.
   When recovery is needed, use `shift codex-captain --cwd <Captain workspace> --keeper`,
   adding `--parent <most recent Captain ID>` when one exists. Configure the wake as in step 3.
6. At shift end, reconcile registered and native successors first. If none exists, save the
   `shift handoff` result and use `shift codex-captain --cwd <Captain workspace> --handoff <file>`.
   Configure the returned thread's wake as in step 3.
7. For archive and rename, use the commands in the capability table and follow creator cleanup
   and native authority rules.

Follow [Captain shifts and handoff](#captain-shifts-and-handoff) for runtime-neutral
lifetime, reinforcement, recovery and handoff rules.

### Retained chats and owner-message forwarding

The [intake prompt](../phalanx/prompts/intake.md) owns direct-request routing and fallback.
The [forwarding prompt](../phalanx/prompts/forwarding.md) owns forwarding other owner
input, display naming and retirement. Captain startup owns [dashboard handling](../phalanx/prompts/captain.md#first-wake).
For request-specific authority gaps and failed forwarding, apply the Captain's
[authority policy](../phalanx/prompts/captain.md#authority-and-shift-lifetime):
pending requests do not suspend unrelated authorized coordination or existing wakes.
Captain-wide authority and safety stops remain binding.
The API derives `dashboard_url` from the configured base plus `/operator/`, including host,
port and path. `shift current` resolves across all Captain history, not just recent rows.

Forwarding is composed into `shift prompt captain`, `shift prompt keeper` and generated
handoffs. Existing chats don't receive prompt changes automatically; refresh them under the
[policy adoption boundary](deployment.md#standing-authority-for-compatible-upgrades).

Watch the run on the [operator board](work-items.md#operator-work-board), which shows each item's writer, the live Captains and the flags. `GET /v1/captains` and `GET /v1/flags` return the same data.
