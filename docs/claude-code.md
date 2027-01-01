# Claude Code runtime

Claude Code runs Phalanx Captains and writers as visible terminal sessions that open by
worktree path, like the [Codex launcher](codex-launch.md). The shared stage and recovery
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

Phalanx starts that terminal without the Captain's Claude Code session markers. On Windows it
also adds `PATH` directories installed since the Captain started, so no wrapper script is needed.
A launcher that hands off to an already running terminal program may not pass this environment on.
On macOS and Linux, restart the Captain if its `PATH` predates a new tool directory.

`shift start` records a UUID session reference as `claude-code://sessions/<UUID>`. It scopes
the identity but has no openable link, so Scribe shows it as a recorded session.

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

## Launch a writer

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
