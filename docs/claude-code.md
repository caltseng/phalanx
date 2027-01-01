# Claude Code runtime

Claude Code runs Phalanx Captains and writers as visible sessions that open by worktree path,
like the [Codex launcher](codex-launch.md). They run in terminals by default, or in the
[Claude desktop app](#desktop-app-sessions) if the owner selects it. The shared stage and recovery
contract is unchanged. The adapter is covered by contract tests, and a live Captain has run
scheduled wakes. The pilot stays open; see the [Claude Code audit](pilots/claude-code-audit.md)
for measurements and remaining gaps.

## Configuration

Set the shift config's `runtime` to `claude-code`. `session_workspace` is not needed.

- Optional `claude_code` is the Claude Code client argv that `shift claude-writer` starts.
  Default: `["claude"]`. Writer permission flags, such as `--permission-mode`, are the owner's
  trust decision. On Windows, name a `.cmd` client by its bare name on `PATH`; `start` cannot run
  one from a full path that contains spaces.
- Optional `claude_code_terminal` is an argv prefix that opens a new visible terminal and runs
  the rest of its arguments in the current directory, such as `["cmd", "/c", "start", ""]` on
  Windows. The empty argument is the window title that `start` expects; keep it. Without this
  setting, `shift claude-writer` returns the command to start instead.

- Optional `claude_code_launch` selects where writers start: `terminal` (default), `app`, or
  `app-or-terminal`, which also needs `claude_code_terminal`. See
  [Desktop app sessions](#desktop-app-sessions).

Phalanx starts that terminal without the Captain's Claude Code session markers. On Windows it
also adds `PATH` directories installed since the Captain started, so no wrapper script is needed.
A launcher that hands off to an already running terminal program may not pass this environment on.
On macOS and Linux, restart the Captain if its `PATH` predates a new tool directory.

`shift start` records a UUID session reference as `claude-code://sessions/<UUID>`. It scopes
the identity but has no openable link, so Scribe shows it as a recorded session. Writers in the
desktop app are the exception: Scribe opens them with the link the app reported.

## Runtime capabilities

See the Claude Code column in [runtime capabilities](runtime-capabilities.md).

## Check readiness

Before registering a Captain, run `phx shift claude-readiness`. It needs no Phalanx token and
reports every prerequisite at once, without account details. Phalanx changes nothing, though
Claude Code may update its own startup bookkeeping when asked for its sign-in status. Tools are
looked up on the `PATH` that writers start with:

| Check | States | Who fixes it |
| --- | --- | --- |
| `claude_cli`, `gh_cli` | `found`, **`missing`** | Agent installs it |
| `claude_login`, `gh_login` | `signed_in`, **`signed_out`**, `unknown` | Owner runs `claude auth login` or `gh auth login` |
| `claude_code_terminal` | `configured`, `not_configured` | Agent sets it; writers can still be started manually |
| `worktrees_trust` | `trusted`, **`untrusted`**, `unknown` | Owner answers the prompt in the `worktrees` folder |

`actions` lists the exact fix and its `actor` for each check that isn't ready. The Captain applies
`agent` fixes within its authority and asks the owner for `owner` fixes. States in bold block launches.
`unknown` never blocks: a tool timed out (10 seconds each), GitHub couldn't be reached,
`claude_code` is a wrapper, Claude Code has never run with this configuration directory, or no
trust answer is recorded. `trusted` describes the `worktrees` folder itself; Claude Code doesn't
document whether Git worktrees inside it inherit that answer, so a writer may still prompt.
With `claude_code_launch` set to `app`, only the `gh` and trust checks run; the app has its own
client and sign-in.

`shift start`, every heartbeat or wake, and `shift launch` repeat the check as
`runtime_readiness`. A blocker appears on that Captain in Scribe and stops it from running
`shift launch`, including for report items, replays and replacements; its running writers and
other eligible Captains continue. After a fix, run `shift heartbeat` or wait for the next wake
to clear it; don't rerun `shift start`. Phalanx never signs in, answers trust
prompts or edits permission settings.

## Start a Captain

1. After the [readiness check](#check-readiness), start the Captain in a visible terminal with a fresh UUID, for example
   `claude --session-id <UUID>`, and ask it to print `phx shift prompt captain` and follow it.
   Its first wake registers it with `shift start --session-ref <that UUID>`.
2. Wake the Captain every 5 minutes from its own session, using one of:
   - **Scheduled task:** ask the Captain to create a recurring `CronCreate` task with schedule
     `*/5 * * * *` and the wake prompt. See [Scheduled wakes](#scheduled-wakes).
   - **Sleep loop:** after each wake the Captain waits within its shell timeout, for example
     `sleep 300` (PowerShell `Start-Sleep 300`), then runs the wake prompt. Use this when
     scheduled tasks are unavailable, such as with `CLAUDE_CODE_DISABLE_CRON=1`.
3. Read `compaction_count` for the Captain's own ID from
   `shift claude-sessions --cwd <Captain directory>` when it heartbeats.

### Scheduled wakes

The task belongs to the visible Captain session. Per the
[Claude Code documentation](https://code.claude.com/docs/en/scheduled-tasks) (checked 2027-01-01):

| Event | What happens to the wake |
| --- | --- |
| Session idle | `*/5 * * * *` runs 4 minutes 45 seconds after the previous run. |
| Session busy | The wake waits for the current turn to end, then fires once, however many were due. |
| Session closes | Wakes stop. |
| `claude --resume` or `--continue` | Restores an unexpired recurring task, but not if the session was exited with **Exit and stop tasks**. Missed wakes aren't replayed; the next due one runs. |
| 30 days after creation | The task runs one last time if the session is still running, then deletes itself. Tasks created before v2.1.330 expire after 7 days. |

Captains normally [rotate](../phalanx/prompts/captain.md#authority-and-shift-lifetime) well before
expiry, and each successor schedules its own wake. To keep a longer-lived session waking, cancel
and recreate the task before it expires.

### Recover missed wakes

Scribe shows the Captain as stale and raises `captain_stale` or `no_live_captain` once its
heartbeat passes the [stale window](direct-path.md#captain-shifts-and-handoff). First rule out a
[shared outage](../phalanx/prompts/captain.md#shared-apicontrol-plane-outages). Then run
`phx shift status`: if this Captain has ended, or a successor or another live Captain exists, don't
resume or wake it; the live Captain [retires](direct-sessions.md#retiring-stale-captain-registrations)
a stale registration. If status can't be read, retry before resuming. Otherwise find the Captain's
terminal:

- **Terminal open:** answer any waiting permission prompt or let the running turn finish; a due
  wake then fires. If the session is idle and nothing fires, ask it to list its scheduled tasks
  (`CronList`), recreate the wake if it is missing and run the wake prompt now.
- **Terminal closed:** in a visible terminal at the Captain's original directory, run
  `claude --resume <UUID>` with the UUID from its `claude-code://sessions/<UUID>` reference. Ask
  it to check `CronList`, recreate the wake only if it is missing and run the wake prompt now.
  It keeps the same registration; don't run `shift start` again. Restart a sleep loop the same way.
- **Session can't be resumed:** follow the [keeper](../phalanx/prompts/keeper.md) recovery steps.
  Never start a second Captain while the first may still be running.

## Launch a writer in a terminal

1. The Captain saves a [per-writer launch file](direct-sessions.md#per-writer-launch-files) and runs
   `shift claude-writer --captain <ID> --launch <file>`.
2. The session ID is derived from the writer nonce, so reruns find the same transcript. The
   kickoff is staged as `phalanx-kickoff.md` in the item's Git directory, and the prompt tells
   the session to read it.
3. With `claude_code_terminal` set, Phalanx opens the terminal. Otherwise the result's `argv`
   must be started unchanged in a new visible terminal at its `cwd`, by the Captain or the owner.
   If the launcher or client executable cannot be found or started, the command fails without
   staging a start; fix the named setting and rerun.
4. Rerun the command until it reports `confirmed`. A `pending` result means a start was already
   staged: verify that terminal before using `--restart`, and never start a second one.
5. Report inventory from `shift claude-sessions` on every wake. Entries with an `error` were
   launched elsewhere; inspect them, never adopt them. Treat a missing transcript as
   absence only for the configured Claude Code directory (`CLAUDE_CONFIG_DIR` or `~/.claude`)
   on this host.

## Desktop app sessions

With `claude_code_launch` set to `app` or `app-or-terminal`, the Captain is itself a session in the
Claude desktop app and starts each writer with the app's `start_session` tool. The Phalanx CLI
can't call app tools, so a terminal Captain can't start app writers. The
[audit](pilots/claude-code-audit.md#desktop-app-sessions-2027-01-01) separates what was observed
from what still needs a live pilot.

### Start or move the Captain

1. In the app, open a session on the Captain directory. Tell it, in your own words, to act as the
   Phalanx Captain and to start each writer as its own app session in the worktree Phalanx
   prepared. The app allows starts in another folder only when you asked for them.
2. Have it print `phx shift prompt captain` and follow it. It registers with the transcript UUID
   from its `CLAUDE_CODE_SESSION_ID`. `CLAUDE_CODE_HOST_SESSION_ID` is the app's local ID; don't
   register that one.
3. It wakes itself every 5 minutes as described in [Scheduled wakes](#scheduled-wakes). Keep the
   app running. Check `CronList` after reopening the app or the session.

To move from a live terminal Captain, run the ordinary
[handoff](../phalanx/prompts/captain.md#ending-a-shift) there, give its `kickoff` to the new app
session and let it register with `--parent`. Set `claude_code_launch` once the app Captain is
registered. Confirmed terminal writers keep their sessions, bindings and worktrees. Settle
unconfirmed launches before the handoff; if one remains, either mode finds its session by nonce.

### Launch an app writer

1. Run `shift claude-writer --captain <ID> --launch <file>`. The first run stages the kickoff and
   returns `not_started` with `start_session`: the exact arguments for the app tool. `cwd` is the
   prepared worktree in the system's own spelling (the app refuses others) and `use_worktree` is
   false, so the app creates no worktree.
2. Call `start_session` once with those arguments unchanged.
3. Read the session's `link` from `list_sessions`, then rerun the command with
   `--app-session <local ID> --app-link <link>`. Repeat until it reports `confirmed`. Omit
   `--app-link` if the app returns no link; never build one.

| Result | Meaning | Next step |
| --- | --- | --- |
| `confirmed` | One transcript at the worktree carries the exact nonce, and the writer is bound to it | None |
| `pending` | A start was requested but not recorded, or several sessions carry the nonce | Follow `reason`. Use `--restart` only after `list_sessions`, including archived sessions, shows none at `cwd` |
| `waiting` | The app refused the start; the reservation is released and the item is held | See [Unattended starts](#unattended-starts) |

### Two IDs, one session

The writer's `session_id` is the transcript UUID. The app's `local_<UUID>` ID is kept in the
writer's `session_url`, the `claude://` link that Scribe opens on the computer running the app.
On heartbeats, report the UUID with `--session` and the local ID with
`--session-alias <UUID> <local ID>`, so they count as one session. Without an app link, and for
Captains, Scribe shows a recorded session that it can't open.

### Unattended starts

The app's instructions say it refuses `start_session` on turns begun by another session's message
or an automated event. A scheduled wake is expected to count as one. Never work around a refusal,
for example by relaying the request through another session. Rerun `shift claude-writer` with
`--refused "<exact text>"`, only when the app said it started nothing. Then:

- **`app`:** Phalanx withdraws the reservation and records a `held` action, so Scribe shows the item
  as waiting for the owner. When the owner next messages the Captain, it records
  `shift action --action released` for each such item and launches it during that turn.
- **`app-or-terminal`:** Phalanx starts that writer in the configured terminal. Choose this to keep
  unattended dispatch working.

### Messages and permissions

Message a writer with `SendMessage`, using its name from `ListAgents`. Terminal and app sessions on
the same computer are both listed. A session in a different permission mode can hold or drop the
message and nothing reports back from an app session, so check the writer's Phalanx progress rather
than assuming delivery. The owner chooses the app's permission mode.

### Archive

Archiving stops the session, and the app may delete its worktree, including files Git ignores.
Anthropic doesn't document what happens to a worktree the app didn't create. Until the pilot shows
that the app keeps it, don't call `archive_session` for a session whose folder is a Phalanx worktree:
record `archive-result --outcome blocked` with that reason. Turn off
**Auto-archive sessions after PR merge or close** in the app's Code settings for the same reason.

For a Captain or helper with no Git worktree, call `archive_session` once after the
[creator-owned cleanup](../phalanx/prompts/cleanup.md#creator-owned-cleanup) checks pass and the
owner has agreed to archive that session, which the tool requires. Pass its local ID, and record
the result under the transcript UUID.
