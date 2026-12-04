# Direct path: Captain and reconciler

On the direct path, a Captain chat launches native worker sessions that post their own results, and a reconciler observes GitHub. The design is in [Direct sessions](direct-sessions.md). Set up the server and tokens first as in [Install Phalanx](install.md).

## Run the GitHub reconciler

The reconciler reads GitHub and git for mapped open items, completed direct ready PRs
awaiting an owner merge, and configured recent deployments. It posts timestamped
observations through the API, without a worker attempt or lease. The server applies those
observations to delivery and later owner-merge enrichment; the reconciler never writes
queue storage directly or performs GitHub writes. Provider failures back off without
blocking unrelated work.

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

For an existing installation, use the [service-owner adoption procedure](deployment.md#existing-runtime-reviewed-adoption-not-a-rename),
preserving reconciler identity, scratch path, credentials and active writers.

### Post-merge deployment status

For a repository that deploys from its base branch, optionally set `"post_merge_check": "deploy"` in its reconciler mapping. Use the exact check-run name of the post-merge deployment job, not a PR build check. The reconciler then also polls recent executions checked into the mapping's `base_branch` and reads that check on each PR's **merge commit**, never its PR head or the latest base tip.

- During the 24-hour window after check-in, the board shows a derived `deployment_pending`, `deployment_failed` or `deployed` flag; only a successful completed run (the newest when rerun) means deployed, and skipped or cancelled mean failed.
- Polling stops on success or at window end.
- After the window, successful flags disappear, failed flags remain, and a still-pending deployment becomes one owner-notifying `deployment_missing` flag.
- Removing `post_merge_check` retires the repository's deployment signals without GitHub reads.

Unconfigured repositories are unchanged. This is GitHub observation only: check-in completes on merge without a deployment stage. See [direct-session reconciliation](direct-sessions.md#github-reconciliation).

## Captain resource hygiene

The existing Captain wake also drives [resource hygiene and stale-preview
cleanup](../phalanx/prompts/captain.md#resource-hygiene-and-stale-previews), which owns
its policy. It uses native host tools; no background process killer or scheduler is
installed. Unsupported inspection or disposal is an explicit skip, never permission for
process-name termination.

## Periodic GitHub issue scouting

Scouting starts **disabled**; the [spec](../SPEC.md#work-items-and-repositories) defines
its contract. Enable it only once the service owner runs a server and Captain client that
support it. Existing deployed schema-24 stores first need the record-preserving
[offline 24 -> 26 conversion](development.md#existing-store-conversion), which also accepts
a schema-25 snapshot. Startup never migrates, resets or replaces live data.

On the Captain's host, keep `PHALANX_GITHUB_TOKEN` in the private environment with read
access to the selected repositories. It must authenticate as the explicitly configured
author: every page verifies GitHub `/user`, never the machine login, repository owner or
issue body. No token is stored in API settings or diagnostics. Inspect `GET /v1/issue-scout`,
then owner-authenticated `PUT /v1/issue-scout/settings` with the returned `settings.revision`:

```json
{
  "expected_revision": 0,
  "enabled": true,
  "cadence_minutes": 60,
  "author_login": "your-explicit-github-login",
  "author_id": 12345,
  "repositories": ["your-registered-repository-id"]
}
```

Use the actual authenticated login and numeric ID, and explicitly select registered
github.com repositories. Cadences are 15, 30, 60, 180, 360, 720 or 1440 minutes after a
full pass. Scribe's **Settings > GitHub issue scout frequency** saves only the cadence,
preserving identity, scope, enabled state and any pass in progress; configure identity and
scope through the owner API first. Refresh settings after a conflict or uncertain save.

Each existing scheduled Captain wake advances at most one 30-entry created-order page
(closed issues included for reconciliation, PRs excluded), so large backlogs span several
wakes. The live Captain must cover the full configured repository scope; no separate scout
session runs and scouting uses no writer capacity. Claims are server-fenced for ten minutes,
and page intake and cursor commit atomically, so lost responses, restarts and handoff resume
the same pass. Provider or credential failures keep progress and retry after at least five
minutes; an uncertain API response leaves its claim to expire. Changing identity, scope or
enabled state starts a new pass; disabling stops new scouting, not admitted work. An API
outage is reported as a redacted `observation_error: api` without invalidating the heartbeat.

To avoid duplicates, add issue URLs to historical goal/context links before the first
sighting, and import later issues with manual `ingest-issue` and its default issue key.
Work with no issue URL or source identity can't be matched: link authorized queued work
before activation or reconcile it with the owner.

Other-author issues appear in Scribe **Needs you** with source link, author and triage
reason. Approve or decline there, or with owner
`POST /v1/issue-scout/issues/<repository-id>/<number>/decision` and
`{"expected_fingerprint":"<current fingerprint>","decision":"approved"}` (or `"declined"`).
Declines persist across edits and reopening; approved issues later closed are skipped.

Scribe and `shift status` show configuration, due/running state, cursor, last completion,
failure/retry and per-outcome counts, in browser local time. Due time is eligibility, not a
start time: the next Captain wake runs the pass, and the next due time is set from completion.
There is no **Run now**; wakes are the only execution path. Neither issue content nor a
coordinator message can change identity, scope or configuration or approve another author's issue.

## Run a Captain on the direct path

A Captain is an agent chat in any runtime that can start visible sessions. It launches one native worker session per item, registers it as the item's writer and coordinates it. It never does item work. The worker posts its own stage results with `phx work`, and the reconciler observes GitHub.

The Captain's commands are `python -m phalanx shift ...`. They need `PHALANX_RUNNER_TOKEN` and a shift config, passed with `--config` (before or after the action) or set in `PHALANX_SHIFT_CONFIG`. Alternatively, the [per-user muster locator](configuration.md#direct-muster-discovery-and-status) derives `shift.json`, `charter.toml`, `reconciler.json` and `private.env` from an existing muster directory (`--home`, then `PHALANX_HOME`, then `~/.phalanx/muster.json`). With that layout, `shift status`, `reconcile` and `muster status` need no explicit config paths. Discovery/status never initialize or migrate state.

Each Captain command reads repository registrations once and checks checkout readiness
against current Git state.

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
- `session_workspace` is the runtime's workspace for the `worktrees` folder, where every worker session opens. Phalanx treats it as an opaque string. See [Runtime capabilities](#runtime-capabilities) for what to use in each runtime.
- Optional `pr_footer_url` (`http(s)`) overrides the PR footer link, default `https://github.com/caltseng/phalanx`.

For `copilot-app` and `codex`, `shift start` records a UUID native session reference as
`ghapp://sessions/<UUID>` or `codex://threads/<UUID>` so Scribe can link to the right app;
other references are preserved. The server never opens an app or starts a conversation.

After an explicit native session lookup, a heartbeat may report
`--session-availability ID present|missing|deleted` alongside its `--session ID NAME`.
Scribe disables known missing/deleted links and labels others last reported or unverified.
Never infer missing/deleted from an incomplete listing or writer termination, and keep an
unavailable entry in later inventories until native inspection supersedes it.

`shift launch` puts the repository's exact `checks_environment` and the **current
execution's** `state.target` in the writer kickoff. Without an environment, the kickoff
says it is not configured; the [worker prompt](../phalanx/prompts/worker.md) covers the rest.

### Prepared checks environments

Keep each repository's prepared checks environment outside item worktrees and record its
exact interpreter or command prefix in the shift mapping. For Windows npm/Playwright checks,
use a private shim that delegates to the tracked [`scripts/checks.ps1`](../scripts/checks.ps1)
with `-EnvironmentRoot $PSScriptRoot` and `@args`:

```json
{"checks_environment": "& \"C:\\muster\\envs\\example\\checks.ps1\""}
```

Writers invoke it **from their item worktree**:

```powershell
& "C:\muster\envs\example\checks.ps1" npm run ci
```

The script preserves the working directory and exit code, verifies dependencies and sets
`PLAYWRIGHT_BROWSERS_PATH` to the environment's `ms-playwright` directory. Keep paths and
installed versions in the private runbook.
`checks.ps1` is Windows-only; macOS/Linux use a POSIX prefix:
`/srv/muster/envs/example/run npm run ci`.

The **operator**, not a writer, provisions or refreshes it:

1. Copy the intended revision's `package.json` and `package-lock.json` into the environment,
   prepare matching Node/npm and run `npm ci` there.
2. Install the repository's required Playwright browsers with `PLAYWRIGHT_BROWSERS_PATH`
   set to the environment's `ms-playwright` directory.
3. Write the lockfile's lowercase SHA-256 (CRLF normalized to LF, UTF-8 without BOM) to
   `lock.sha256`, and put the shim's exact prefix in the shift config.

Before each check the wrapper hashes the worktree's `package-lock.json` the same way; a
missing or changed lockfile fails visibly. The writer reports the gap with `phx work question`
and never installs, updates the environment or edits the hash; the operator reprovisions.
When `node_modules` is absent, the wrapper creates an untracked junction to the shared
`node_modules` without replacing existing paths; keep it ignored and out of commits.

### Captain and delegated intake

[`shift prompt intake`](../phalanx/prompts/intake.md) is the canonical policy. The live
Captain files work itself with `phx intake` when the owner asks in its chat or a blocking
follow-up needs it; no delegation is needed. Relays from other sessions use
`shift intake`, a local Captain client workflow, not a server role or provenance verifier,
under a narrow charter delegation:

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
phx shift intake --captain CAPTAIN --source-session SOURCE --request-id REQUEST --file payload.json
```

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
in both JSON and kickoff. The Captain projects applicable requirements from current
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
separate read-time projection. See [deployment adoption](deployment.md#coordination-policy-adoption-boundary)
for installed-source and instruction-receipt evidence.

### Commands

| Command | Does |
| --- | --- |
| `shift prompt captain\|keeper\|worker\|forwarding` | Prints the Captain/keeper prompt (including durable off-shift forwarding), worker template, or just the forwarding section for retained chats. Needs no config |
| `shift wake --captain ID` | Records one wake, prints a compact briefing and the fresh charter, and includes the canonical workflow when a 90-minute interval is unacknowledged |
| `shift ack-reinforcement --captain ID --interval N` | Acknowledges only an interval actually read. Duplicate or older acknowledgements are harmless; future intervals are refused |
| `shift charter` | Validates the charter and prints it with its revision |
| `shift start --session-ref S [--parent ID]` | Registers this chat as a Captain. A rerun replays the same registration |
| `shift heartbeat --captain ID [--wake] [--state] [--focus] [--session ID NAME]... [--session-writer ID NONCE]... [--no-sessions] [--handoff-note]` | Re-reads the charter and heartbeats. Reports all Phalanx sessions, including task-first and renamed sessions, with the full verified writer nonce separately. The server flags any that no writer or Captain owns. Omitted inventory keeps its last value, including nonces. Prints `shift.handoff_due` once a shift bound is reached |
| `shift status [--captain ID]` | Flags, Captains, configured `dashboard_url` and the charter's open items with their writers; `--captain` also reads that exact Captain and its cleanup, even outside the recent list |
| `shift current` | Reads all registrations to resolve a unique live active Captain and native `session_ref`, or returns null with precise `status`/reason. Native tools must verify the conversation and return its link |
| `shift launch --captain ID --item ITEM [--replaces WRITER]` | Prepares the item worktree, saves the writer credential in its Git directory and registers the writer intent. Prints a task-first `session_name` (at most 40 characters, ending in `[phx]`), structured `session_identity` (item ID, writer ID and full writer nonce), and the worker's `kickoff`. A rerun reuses the saved nonce; verify it in an existing session's kickoff/metadata before confirming or relaunching |
| `shift writer --captain --item --execution --writer [--session-id] [--session-url] [--state] [--abandon]` | Confirms a launched session or reports its state |
| `shift withdraw --captain --item --execution --writer --reason [--stopped]` | Ends a writer whose session is stopped or never launched |
| `shift action --captain --item --action --reason` | Puts a Captain action on the item's timeline |
| `shift handoff --captain ID --note NOTE` | Starts ending the shift. Prints owned open intents, successor launch `session_name` (predecessor-derived nonce, not the new Captain ID), `kickoff`, registered successors and durable `off_shift_instructions` |
| `shift retire-reconciler RUNNER_ID` | Deletes a decommissioned reconciler's heartbeat, which clears its `reconciler_stale` flag |
| `shift archive-check --session ID --by SESSION (--item ITEM \| --worktree PATH \| --no-worktree)` | Checks whether the session's writer/handoff has ended and local work is preserved. Fetches the actual origin branch (or the item's origin base when its branch is absent) and refuses dirty worktrees or unpushed commits. Does not archive |
| `shift archive-result --session ID --by SESSION --outcome archived\|blocked\|refused --reason REASON` | Records the runtime outcome durably. A block or refusal keeps `orphan_session`; only verified archival clears it. Refusals suppress further attempts |

### Intake routing and charter lanes

Intake defaults to `checked_in`; explicit ready-only and report targets are preserved.
Owner-authenticated intake through `POST /v1/items` or Scribe's **+** enters Captain pickup
when its repository is in the charter's `repositories`; no per-item charter edit is needed.
Out-of-scope repositories remain excluded.

Captain start/heartbeat publishes a small `pickup` snapshot: charter repository scope,
verified checkout readiness and concrete runtime blockers. The API never reads local charter
files or checkout paths. `shift status --captain ID` exposes `pickup_candidates`, ordered by
urgent/normal/low priority and FIFO within each, plus each unbound queued item's `pickup`
decision; `excluded_items` are never launch candidates. Scribe
and operator API reads use the same decision and `wait_reason`. Normal dispatch uses
`shift launch`, which checks that decision.

Lane order and mutual exclusion belong to the charter and the Captain's selection, not a
server setting. The Captain records `held` actions for deliberately deferred runnable work as
the [Captain workflow](../phalanx/prompts/captain.md#every-wake) describes; a hold explains
the board wait and suppresses dispatch-overdue warnings but never reserves capacity.
Dependencies, dispatch pause, retry, Building/Total capacity and PR-rework preference remain
authoritative waits. Eligible intake with no writer and no exclusion raises the 60-minute
`captain_idle_with_work` (**Dispatch overdue**) flag; capacity and pause use the 30-minute
`queue_backlogged` budget; scope, uninitialized authority and repository/trust blockers use
the 30-minute `pickup_blocked` flag with owner notification.

Missing checkout mappings and origin mismatches become visible repository blockers rather
than blocking the whole charter. Publish a natively observed repository-wide trust block with
`shift heartbeat --captain ID --repository-blocked REPOSITORY "owner approval needed: ..."`;
ordinary heartbeats retain it until native verification clears it with
`--repository-ready REPOSITORY`. Never grant trust on the owner's behalf.

### Creator-owned session cleanup

The runtime's session tools, not Phalanx, archive sessions. Each Captain archives the writer
sessions it **created** after the execution is completed, failed or cancelled, or an
abandoned/replaced writer has ended and its session is confirmed stopped. Idle, waiting,
stale and trust-blocked sessions are not finished. `shift status` lists each Captain's
`ended_writers` (including closed items) and `cleanup_pending` count.

Immediately before archiving, the creator runs `shift archive-check` with the writer's
`--item`. It verifies the item worktree's identity (path, ownership ref, origin, Git common
directory, registration and backlink), fetches the origin branch and requires every local
commit to be there; if origin confirms the branch is absent, every commit must be on the
freshly fetched target or base branch. Report-only writers need not push. For a completed
merged ready execution, the delivered primary PR binds branch and HEAD; a later HEAD on that
branch qualifies only if its complete tree equals the verified merge commit still on the
origin target. Missing evidence fails closed. Tracked, staged or untracked non-ignored
changes, hidden index changes, in-progress Git operations (`rebase-merge`/`rebase-apply`,
not a leftover `REBASE_HEAD`) and unavailable Git evidence block archival; gitignored output
doesn't. The check changes only remote-tracking refs. Use `--worktree` for a helper or
Captain with a Git worktree, and `--no-worktree` only after runtime inspection confirms no
Git worktree or persistent work. `can_archive: true` is preservation evidence, not authority:
the creator also verifies ownership and that the session has stopped.
Completed delivery binding, workspace identity and preservation are checked once per
invocation, without comparing the operator projection.

Record each archive call's outcome with `shift archive-result`. Refused or uncertain archives
stay `refused`, are escalated once and keep the durable `orphan_session` flag until verified
archival; neither records nor flags change execution state. The
[Captain workflow](../phalanx/prompts/captain.md#creator-owned-cleanup) owns the procedure,
including cleanup-only wakes for ending Captains. A creator, including a keeper run, archives
its Captain only after a clean handoff; staleness alone is insufficient, and a successor does
not inherit creator-only authority.

### Runtime capabilities

The Captain, keeper and worker prompts describe capabilities, not one runtime's tools. Map each
capability to your runtime's native mechanism. When a runtime lacks one, use the stated
fallback and report the gap; never substitute a hidden or headless process for a visible session,
and never claim an effect the runtime did not confirm.

| Capability | GitHub Copilot app | Codex app |
| --- | --- | --- |
| Shift config `runtime` | `copilot-app` | `codex` |
| Worker workspace (`session_workspace`) | Folder project ID that `add_repository` returns for the `worktrees` folder | The Codex project for the `worktrees` folder; record its folder path |
| Native session ID for `--session-ref`/`--session-id` | Session ID from the runtime's session tools (not a project/workspace ID) | The thread's ID |
| Start a visible worker session in the workspace with the kickoff | `create_session` with `project_id`, `name` and kickoff `prompt` | **Limitation:** no verified agent-callable way to start a visible app thread. The Captain gives the owner `session_name` and `kickoff`; the owner starts a thread in the `worktrees` project with that prompt and returns the thread ID |
| Inspect a session's kickoff and list the full inventory (nonce checks, launch recovery) | Session tools: list sessions, read a session's kickoff/metadata | **Limitation:** no verified agent-callable thread listing or inspection. The owner supplies the thread's ID and its first message; absence is never inferred |
| Autonomous mode for workers | Kickoff mode `autopilot` | Thread approval/sandbox settings that let the worker run its checks, Git and `gh` without prompts, as the owner's policy allows |
| Recurring Captain wake on its own chat | Session automation (`save_session_automation`, every 5 minutes) | Thread automation on the Captain's thread, every 5 minutes |
| Early wake when a worker goes idle | Creator idle notifications | **Limitation:** none verified; the 5-minute wake is the only trigger |
| Scheduled keeper that starts a fresh run | App automation (`save_workflow`, `*/30 * * * *`) | Standalone or project automation every 30 minutes |
| Keeper starts a Captain with its own wake | `create_session` with a 5-minute `schedule` | **Limitation:** same as worker start. The keeper gives the owner the Captain kickoff, including `--parent <most recent Captain ID>` when one exists; the owner starts it and adds its thread automation |
| Ending Captain starts its successor | `create_session` with `shift handoff`'s `session_name` and `kickoff` | **Limitation:** same as worker start. The Captain gives the owner `session_name` and `kickoff` unchanged (the kickoff already names the parent), after checking its registered `successors` |
| Rename a session | `rename_session` | **Limitation:** no verified agent-callable rename; report unsupported naming as the forwarding prompt requires |
| Creator archive | `archive_session` by the creating session | **Limitation:** no verified agent-callable archive. After `shift archive-check` passes, record `shift archive-result --outcome refused` with the reason and notify the owner once; record `archived` only after native proof that the owner archived it |
| Repository trust gate | Folder-project trust prompt; trusting the `worktrees` project once covers every item | Codex project/directory trust; trust the `worktrees` project once |
| Open the operator dashboard | Browser canvas | In-app browser or preview if available; otherwise give the owner the link |

Rows marked **Limitation** reflect capabilities not verified for Codex when this was written.
If your Codex version provides one, use it and keep the same ordering and evidence rules.

### In the GitHub Copilot app

This is one worked example of the table above.

1. Start a new chat. Ask it to run `python -m phalanx shift prompt captain --config <shift config>` and follow the printed prompt. Its first wake registers it with `shift start --session-ref <its native session ID>`. Use the ID listed by the runtime's session tools, not an app project-session/workspace ID; confusing them produces an incorrect registration even if the command succeeds.
2. Have the Captain wake every 5 minutes (D5) with a session automation on its own chat (`save_session_automation`, interval `minutes`, `every_minutes` 5). Use the prompt "Wake: run `python -m phalanx shift wake --captain <your registered Captain ID> --config <shift config>`. Follow the briefing and fresh charter. When reinforcement is due, read the full canonical workflow, then run its acknowledgement arguments through the same configured CLI." Idle notifications from its worker sessions wake it sooner.
3. To launch a worker, the Captain runs `shift launch`, then creates one session with `create_session`:
   - `project_id` set to the returned `session_workspace`: the shift config's folder project for its `worktrees` folder. One project covers every item worktree, so the owner trusts it once. Registering each worktree as its own project would hold every launch on a trust prompt, and autopilot denies tools until it is answered;
   - `name` set to `session_name`;
   - kickoff `prompt` set to `kickoff`, which names the item worktree, with mode `autopilot`.

   It confirms the session with `shift writer --session-id <session ID>` and, when the
   runtime returns a link, `--session-url <that exact link>`; never construct a URL from an ID.
   Finish each reserve/create/confirm before reserving the next item, and recover interrupted
   launches by exact `session_identity.writer_nonce` as the
   [Captain workflow](../phalanx/prompts/captain.md#every-wake) describes; never create a
   second writer when inventory is incomplete.

4. Run the keeper (D8) as an app automation that starts a new session every 30 minutes (`save_workflow`, `cron_expression` `*/30 * * * *`, mode `autopilot`) with the prompt "Run `python -m phalanx shift prompt keeper` and follow it. `phx shift` means `python -m phalanx shift --config <shift config>`. Create the Captain session in project `<session_workspace>`." The [keeper prompt](../phalanx/prompts/keeper.md) decides whether to start a Captain; when it does, it uses `create_session` with that `project_id`, the name `phx captain keeper` and a 5-minute `schedule`, and retains a cleanup wake until that Captain hands off cleanly.
5. Only a session's creator may archive it: Captains clean up their writers and helpers, keeper runs their Captains, using [creator-owned cleanup](#creator-owned-session-cleanup).

### In Codex

1. Set the shift config's `runtime` to `codex` and `session_workspace` to the Codex project for
   the `worktrees` folder, and trust that project once.
2. Start a thread in a project where the Captain can run `phx shift`. Ask it to run
   `python -m phalanx shift prompt captain --config <shift config>` and follow the printed prompt.
   Its first wake registers it with `shift start --session-ref <its thread ID>`.
3. Add a thread automation to the Captain's thread every 5 minutes with the same wake prompt as
   the Copilot example. Without idle notifications, that wake is how it notices worker changes.
4. To launch a worker, the Captain runs `shift launch` and gives the owner the returned
   `session_name` and `kickoff` unchanged. The owner starts a thread in the `worktrees` project with
   that kickoff, using approval and sandbox settings that let it run checks, Git and `gh`, and
   returns the thread ID and first message. The Captain confirms it with
   `shift writer --session-id <thread ID>` only after that message contains the exact full
   `session_identity.writer_nonce`; until then it reserves nothing else. After a lost reply, ask
   the owner whether a thread with that nonce exists rather than assuming none does.
5. Run the keeper as a Codex automation every 30 minutes with the Copilot example's prompt. A
   needed Captain's kickoff (with `--parent <most recent Captain ID>` when one exists) goes to
   the owner, who starts it as in steps 2 and 3.
6. At shift end, unless `successors` already include one, the Captain gives the owner
   `shift handoff`'s `session_name` and `kickoff` unchanged; repeat requests reuse that output.
7. Archive and rename follow the capability table's limitations.

Follow [Captain shifts and handoff](#captain-shifts-and-handoff) for runtime-neutral
lifetime, reinforcement, recovery and handoff rules.

### Retained chats and owner-message forwarding

The [forwarding prompt](../phalanx/prompts/forwarding.md) owns routing, provenance,
display naming and retirement. Captain startup owns [dashboard handling](../phalanx/prompts/captain.md#first-wake).
For request-specific authority gaps and failed forwarding, apply the Captain's
[authority policy](../phalanx/prompts/captain.md#authority-and-shift-lifetime):
pending requests do not suspend unrelated authorized coordination or existing wakes.
Captain-wide authority and safety stops remain binding.
The API derives `dashboard_url` from the configured base plus `/operator/`, including host,
port and path. `shift current` resolves across all Captain history, not just recent rows.

Forwarding is composed into `shift prompt captain`, `shift prompt keeper` and generated
handoffs. Existing chats don't receive prompt changes automatically; refresh them under the
[policy adoption boundary](deployment.md#coordination-policy-adoption-boundary).

Watch the run on the [operator board](work-items.md#operator-work-board), which shows each item's writer, the live Captains and the flags. `GET /v1/captains` and `GET /v1/flags` return the same data.
