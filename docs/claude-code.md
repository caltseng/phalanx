# Claude Code runtime

Claude Code runs Phalanx Captains and writers as visible sessions that open by worktree path,
like the [Codex launcher](codex-launch.md). They run in terminals by default, or in the
[Claude desktop app](#desktop-app-sessions) if the owner selects it. Writers can also run as
[background sessions](#background-writers) without a window. The shared stage and recovery
contract is unchanged. The adapter is covered by contract tests, and a live Captain has run
scheduled wakes. The pilot stays open; see the [Claude Code audit](pilots/claude-code-audit.md)
for measurements and remaining gaps.

## Configuration

Set the shift config's `runtime` to `claude-code`. `session_workspace` is not needed.

- Optional `claude_code` is the Claude Code client argv that `shift claude-writer` starts.
  Default: `["claude"]`. Writer permission flags, such as `--permission-mode`, are the owner's
  trust decision. Name either client by its bare name on `PATH` or an absolute path; see
  [host tools](host-tools.md). On Windows, name a `.cmd` client by its bare name on `PATH`; `start` cannot run
  one from a full path that contains spaces.
  Phalanx adds `--no-chrome`, because writers and Captains don't need the owner's browser. To give
  them browser tools, add `--chrome` here; see [Startup questions](#startup-questions).
- Optional `claude_code_terminal` is an argv prefix that opens a new visible terminal and runs
  the rest of its arguments in the current directory, such as `["cmd", "/c", "start", ""]` on
  Windows. The empty argument is the window title that `start` expects; keep it. Without this
  setting, `shift claude-writer` returns the command to start instead.

- Optional `claude_code_launch` selects where writers start: `terminal` (default), `app`,
  `app-or-terminal`, which also needs `claude_code_terminal`, or `background`. See
  [Desktop app sessions](#desktop-app-sessions) and [Background writers](#background-writers).

Phalanx starts that terminal without the Captain's Claude Code session markers. On Windows it
also adds `PATH` directories installed since the Captain started, so no wrapper script is needed.
`PATH` leaves out the directories that [host tools](host-tools.md) never come from.
On Windows, `cmd` in that terminal runs a program in the current directory only as `.\name`.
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
| `repository_trust`, per mapped repository | `trusted`, `untrusted` (holds back only that repository), `unknown` | Owner answers the prompt in that checkout; see [Folder trust](#folder-trust) |

`actions` lists the exact fix and its `actor` for each check that isn't ready. The Captain applies
`agent` fixes within its authority and asks the owner for `owner` fixes. States in bold block launches.
`unknown` never blocks: a tool timed out (10 seconds each), GitHub couldn't be reached,
`claude_code` is a wrapper, or Claude Code has never run with this configuration directory.
With `claude_code_launch` set to `app`, only the `gh` and trust checks run; the app has its own
client and sign-in.

`shift start`, every heartbeat or wake, and `shift launch` repeat the check as
`runtime_readiness`. A blocker appears on that Captain in Scribe and stops it from running
`shift launch`, including for report items, replays and replacements; its running writers and
other eligible Captains continue. After a fix, run `shift heartbeat` or wait for the next wake
to clear it; don't rerun `shift start`. Phalanx never signs in, answers trust
prompts or edits permission settings.

### Folder trust

Claude Code [documents](https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust)
(checked 2027-01-01) how it applies the folder trust answer:

- In a Git repository, trust belongs to the repository root. A linked worktree uses its **main
  checkout's** root, so one answer in the mapped checkout covers every item worktree.
- Trusting a parent folder doesn't cover a repository inside it. Trusting `worktrees` or a folder
  of checkouts therefore doesn't help writers.
- Trust given in the home directory is never saved.

Phalanx reads the recorded answers from Claude Code's `.claude.json` and never writes them. A
repository without one is `untrusted`: its items wait with the fix as their pickup reason while the
Captain launches other repositories. Once the owner answers, the next heartbeat or wake releases
them. Trust is `unknown`, and never blocks, when that file can't be read, `claude_code` is a
wrapper, writers run only in the desktop app, or the mapped path isn't a main checkout. If Claude
Code doesn't ask in a checkout listed as `untrusted`, update it; older versions may apply trust
differently.

## Start a Captain

Run one command, from any terminal that has `PHALANX_RUNNER_TOKEN`:

```text
phx shift --config captain-claude.json claude-captain --from captain.json --cwd <Captain directory> --open-trust
```

1. **Config.** If `--config` doesn't exist, it is derived from the `--from` Captain config. Repository
   mappings and shared settings are kept; `session_workspace`, `codex_app_server` and `account` are
   dropped; `shift_command` is pointed at the new file. Windows gets the documented terminal
   setting; on macOS and Linux set `claude_code_terminal` yourself. An existing file is used
   unchanged, and the `--from` file is never changed.
2. **Trust.** `missing_trust` lists every mapped repository without a confirmed answer.
   `--open-trust` also opens Claude Code in each `untrusted` checkout, so the owner can answer them
   all in one pass and close those windows. Without a configured terminal, run `claude` in each
   listed checkout instead. Phalanx never answers.
3. **Session.** It opens a visible terminal with a fixed session UUID and the standard Captain
   kickoff. The Captain registers itself. It has no parent unless the last Claude Code Captain to
   end on this host left no successor, which it then replaces. Captains on other runtimes, their writers and their worktrees are left alone.

Rerun the same command at any time; it never opens a second session for a Captain it can find:

| `captain.status` | Meaning | Next step |
| --- | --- | --- |
| `starting`, `resuming` | A terminal was opened | Answer any prompt there |
| `not_started` | No terminal is configured, or `claude_code_launch` uses the desktop app | Follow `next` |
| `pending` | A start was requested but has recorded nothing, or a Claude Code Captain on this host ended under ten minutes ago and its successor may be starting | Find it. Use `--restart` only after verifying that none is open |
| `running`, `unregistered` | The session exists but hasn't registered | Let it finish its first wake |
| `registered` | The Captain is registered | None. If its terminal closed, add `--resume` |
| `ambiguous` | Several Claude Code Captains are registered from this host | Hand off or retire all but one |
| `blocked` | A [readiness](#check-readiness) blocker stops launches | Apply the fix |

If an abandoned start never registered and the owner started and registered a Captain by hand, the
command reports that Captain instead, even with `--restart`. `--restart` repeats only a `pending`
request; to reopen a session that has already recorded activity, use `--resume`. A stale Captain that
already has a successor is never reported or resumed.

`--resume` reopens the same session in its original directory, including one started by hand or by a
handoff. It refuses while Claude Code lists that session as open. That list is undocumented, so check
that the terminal is closed first. The session ID is kept beside the config in
`<config name>.claude-captain.json`; don't delete it while that Captain is open. Delete it only if
that Captain's registration was removed from Phalanx, which otherwise shows as `unregistered`.

Then, in the Captain session:

1. Wake the Captain from its own session, using one of:
   - **Scheduled task:** the Captain keeps exactly one recurring `CronCreate` task, starting at
     `*/5 * * * *`, and [matches it to the server's `next_wake`](#match-the-wake-timer). Its kickoff
     includes these steps.
   - **Sleep loop:** after each wake the Captain waits `next_wake.minutes`, in pieces that fit its
     shell timeout, such as `sleep 300` (PowerShell `Start-Sleep 300`), then runs the wake prompt.
     Use this when scheduled tasks are unavailable, such as with `CLAUDE_CODE_DISABLE_CRON=1`.
2. Read `compaction_count` for the Captain's own ID from
   `shift claude-sessions --cwd <Captain directory>` when it heartbeats.

### Scheduled wakes

The task belongs to the visible Captain session. Per the
[Claude Code documentation](https://code.claude.com/docs/en/scheduled-tasks) (checked 2027-01-02):

| Event | What happens to the wake |
| --- | --- |
| Session idle | `*/5 * * * *` runs 4 minutes 45 seconds after the previous run. Any other recurring task runs late by up to half its period, and at most 30 minutes. |
| Session busy | The wake waits for the current turn to end, then fires once, however many were due. |
| Session closes | Wakes stop. |
| `claude --resume` or `--continue` | Restores an unexpired recurring task, but not if the session was exited with **Exit and stop tasks**. Missed wakes aren't replayed; the next due one runs. |
| 30 days after creation | The task runs one last time if the session is still running, then deletes itself. Tasks created before v2.1.330 expire after 7 days. |

Captains normally [rotate](../phalanx/prompts/captain.md#authority-and-shift-lifetime) well before
expiry, and each successor schedules its own wake. To keep a longer-lived session waking, cancel
and recreate the task before it expires.

### Match the wake timer

The Captain prompt's [backoff](../phalanx/prompts/captain.md#authority-and-shift-lifetime) decides how
long to wait. On each wake, the Captain matches its one task to `next_wake.minutes`:

| `next_wake.minutes` | Schedule | Longest gap between wakes | Shortest stale window |
| --- | --- | --- | --- |
| Under 30 | `*/5 * * * *` | 5 minutes | 15 minutes |
| 30–59 | `*/20 * * * *` | 30 minutes | 40 minutes |
| 60 or more | `*/30 * * * *` | 45 minutes | 70 minutes |

The longest gap is the period plus the lateness above. The
[stale window](direct-path.md#captain-shifts-and-handoff) is the declared wake plus 10 minutes, and at
least 15. A schedule as long as the wait itself would overrun it: `*/30` can leave 45 minutes between
wakes, but a 30-minute wait allows only 40.

- **Return to `*/5 * * * *`** as soon as `shift wake` returns under 30 minutes, because the shorter
  stale window has already started. Also return in any turn that takes in new work, launches a writer,
  starts a handoff or can't complete its wake, including during an outage.
- **Slow down** only at the end of a wake.
- **To change the schedule,** create the new task, confirm it in `CronList`, then delete the old one.
  If creation fails, keep the old task and retry on the next wake.
- **On every wake,** check `CronList`. Create a missing task and delete extras, such as one left by an
  interrupted change.
- **Once the shift has ended** and its cleanup is done, delete the task and don't recreate it.
- **Put these steps in the task's prompt** so they survive compaction.

### Recover missed wakes

Scribe shows the Captain as stale and raises `captain_stale` or `no_live_captain` once its
heartbeat passes the [stale window](direct-path.md#captain-shifts-and-handoff). First rule out a
[shared outage](../phalanx/prompts/captain.md#shared-apicontrol-plane-outages). Then run
`phx shift status`: if this Captain has ended, another live Captain exists, or it has a successor but no
`handoff_note`, don't resume or wake it; the live Captain [retires](direct-sessions.md#retiring-stale-captain-registrations)
a stale registration. If status can't be read, retry before resuming. Otherwise find the Captain's
terminal:

- **Terminal open:** answer any waiting permission prompt or let the running turn finish; a due
  wake then fires. If the session is idle and nothing fires, ask it to list its scheduled tasks
  (`CronList`), restore [one wake task](#match-the-wake-timer) and run the wake prompt now.
- **Terminal closed:** rerun the [start command](#start-a-captain) with `--resume`. It reopens the
  same session and tells it to keep its registration, check `CronList`, restore
  [one wake task](#match-the-wake-timer) and wake now. Restart a sleep loop the same way. While a
  registered successor is open, `--resume` applies to the successor.
- **Session can't be resumed:** let the [scheduled keeper](#keep-it-running) start one successor, or
  follow the [keeper](../phalanx/prompts/keeper.md) recovery steps. Never start a second Captain while
  the first may still be running.

## Start the successor at shift end

The ending Captain saves its `shift handoff` result outside any repository, then runs this from its
own session:

```text
phx shift --config captain-claude.json claude-captain --handoff <file>
```

It opens one visible terminal with a new session UUID and the handoff's kickoff. The successor
schedules its own wakes, then registers that UUID with the ending Captain as its parent. Rerun the
same command on each wake; reruns find that start and never open another.

| `captain.status` | What the ending Captain does |
| --- | --- |
| `starting`, `pending`, `running`, `unregistered` | Stay on shift. The owner answers any prompt in the new terminal |
| `registered` | The successor is registered but hasn't recorded two wakes. Stay on shift |
| `blocked` | The successor reports the listed `blockers`. Stay on shift |
| `ready` | The successor is live, unblocked and has recorded two wakes. Rerun `shift handoff`, then end the shift |
| `ended` | The successor ended before taking over. Stay on shift. Once the owner has fixed the cause, they rerun this command with `--restart` to start another |
| `ambiguous` | More than one successor is live. Reconcile before ending |

The shared [handoff rule](direct-sessions.md#captain-succession) decides who coordinates meanwhile
and when the owner is told.

**Desktop app.** With `claude_code_launch` set to `app` or `app-or-terminal`, the first run returns
`start_session`. Call that tool once with the arguments unchanged, then rerun. If the app refuses
([unattended starts](#unattended-starts)), rerun with `--refused "<exact text>"`:

- **`app`:** the result is `waiting`. The Captain stays on shift until the owner next messages it,
  then reruns with `--restart` and calls `start_session` during that turn.
- **`app-or-terminal`:** the successor opens in the configured terminal.

## Keep it running

The keeper is one short command that an OS scheduler runs every 10 minutes. It isn't a Claude
session and uses no tokens:

```text
phx shift --config captain-claude.json claude-captain --keeper
```

It acts only when it can prove that the Captain's session stopped:

1. Claude Code listed a client process for that exact session, and that process is gone. The keeper
   remembers the process while it is open, so it must have run at least once before the crash unless
   Claude Code left its own record behind.
2. The session has recorded nothing for ten minutes, so the keeper doesn't race someone reopening it.
3. The Phalanx API answers. During an outage the command fails and starts nothing.

If another Claude or Node process reuses a closed client's process ID, the session looks open until that
process exits. Missed heartbeats alone never count. Without proof it reports that and starts nothing; check the
terminal and use `--resume`. Claude Code's process list is undocumented, so a future version could
make the keeper stop recovering until Phalanx is updated.

| Situation | What the keeper does |
| --- | --- |
| Session stopped | Resumes the same session and registration in a visible terminal |
| The resumed session shows no activity for ten minutes, or its transcript or directory is gone | Starts one successor with the lost Captain as its parent |
| Captain ended over ten minutes ago without a successor | Starts one, unless any Captain is live or it ended with `Stop condition met:` under the current charter |
| Captain left a `Stop condition met:` note under the current charter, but a successor that never registered is still recorded | Opens nothing and says why. Drops the record once that Captain has ended and the session is closed. A successor the owner starts after the stop is kept as usual |
| A new session closed before recording anything | Repeats that start once |
| A requested start is still waiting, for example at a prompt | Nothing; the owner answers it, or uses `--restart` after verifying that it closed |
| The Captain being replaced came back or already has a successor | Drops the replacement that never registered |
| A retiring Captain's session stopped before its successor registered | Resumes the retiring Captain and keeps the successor's start. If that Captain doesn't come back, returns to the start that is already waiting and adds no other |
| A retiring Captain's successor took over and later ended | Never resumes the retiring Captain. Treats the successor as the Captain that ended, so an owner stop holds |
| No Claude Code Captain has run on this host | Nothing; [start the first one](#start-a-captain) yourself |

A lock and the session record beside the config make overlapping keepers, retries and restarts find
the same start. Use one config and one keeper per host. A late session that finds it was replaced
stops instead of registering. Other Captains, writers, bindings and worktrees are never changed.

**Schedule it** in the signed-in user's desktop session, so its terminals are visible. Use the
config's `shift_command`, including whatever loads `PHALANX_RUNNER_TOKEN`; don't put the token in the
schedule. Set `claude_code_terminal` first. These schedules haven't been run in a live pilot:

- **Windows:** save the command in a script and run
  `schtasks /Create /TN "Phalanx Captain keeper" /SC MINUTE /MO 10 /IT /TR "<script>"`. `/IT` runs it
  only while that user is signed in. By default, Task Scheduler skips tasks on battery power.
- **macOS:** use a LaunchAgent with `StartInterval` 600 and `AbandonProcessGroup` true, so the
  terminal outlives the pass.
- **Linux:** use a systemd user timer whose service sets `KillMode=process`, with the desktop
  session's display variables. Plain `cron` has no display.

**To stop a Captain on purpose,** disable the OS keeper and any Desktop recovery task first, or let the Captain end its shift with a
note that starts `Stop condition met:`. Otherwise the keeper reopens it.

With `claude_code_launch` set to `app`, use the [app recovery setup](#recover-an-app-captain).
With `app-or-terminal` the keeper opens the session in the terminal; don't also open it in the app.

### What stops when something closes

| What closes | What stops | What brings it back |
| --- | --- | --- |
| Captain's terminal window or tab | That Captain and its wakes. Writers in other terminals continue | Keeper, within about 20 minutes |
| A terminal program holding several tabs | Every Captain and writer session in it | Keeper for the Captain; the Captain then [recovers its writers](direct-sessions.md#failure-and-recovery) |
| Claude desktop app | Captains and writers that run in the app, and their wakes | App recovery setup, or terminal recovery with `app-or-terminal` |
| Sign-out, restart or shutdown | Every session and the keeper | Keeper, once the owner signs in again |
| Sleep | Everything pauses | Resumes on wake; the keeper sees the same process |

The Phalanx server, queue and worktrees aren't affected, unless the server runs on that computer.
The keeper never signs in, answers trust or permission prompts, or changes permission settings. A
session waiting at a prompt counts as open and needs the owner.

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
   staged: verify that terminal before using `--restart`, and never start a second one. If it stays
   pending for two minutes, `reason` says why; see [Startup questions](#startup-questions).
5. Report inventory from `shift claude-sessions` on every wake. Entries with an `error` were
   launched elsewhere; inspect them, never adopt them. Treat a missing transcript as
   absence only for the configured Claude Code directory (`CLAUDE_CONFIG_DIR` or `~/.claude`)
   on this host.

### Startup questions

Claude Code can ask the owner something before it reads the kickoff, such as folder trust or whether
to use a detected Chrome extension. Phalanx never answers such a question or changes Claude Code's settings.

- **Chrome.** [`--no-chrome`](https://code.claude.com/docs/en/chrome) keeps browser tools off for that
  one session, and version 2.1.356 then skips its Chrome question. It is added to terminal and
  [background](#background-writers) writers, and to every terminal Captain start, successor, resume and
  keeper recovery. The desktop app decides for its own sessions.
- **Any other question.** If a terminal writer has recorded nothing two minutes after its start was requested,
  rerunning `shift claude-writer` looks for its process on this host:

| Process | Result |
| --- | --- |
| Running | `reason` says it is probably waiting at a startup question, and `window` names the window. The owner is told once, in **Needs you** and through `notify_command`, which window to answer |
| Not running | `reason` says it closed or never opened. Check any window left open for an error, then use `--restart` |
| Can't be checked | `reason` says so, and nothing else changes |

The Captain reruns the command on each wake and leaves the window open. The notice goes away once the
writer is confirmed, restarted or ended, or a rerun finds its window closed.

## Background writers

With `claude_code_launch` set to `background`, `shift claude-writer` starts each writer with
[`claude --bg`](https://code.claude.com/docs/en/agent-view) in its prepared worktree. No terminal
window is opened, and starts also work on scheduled wakes. It applies to writers only: `shift claude-captain` still
opens Captains and successors in `claude_code_terminal`. The
[pilot](pilots/claude-code-audit.md#unattended-writers-without-a-window-2027-01-02) records what was observed.

1. Run `shift claude-writer --captain <ID> --launch <file>`. It returns `starting` with a
   `background_id`.
2. Rerun until it reports `confirmed`. `--bg` ignores `--session-id`, so Phalanx finds the
   transcript by its exact writer nonce and records that UUID.
3. On `pending`, a start was already requested. Use `--restart` only after `claude agents --json --all`
   and `shift claude-sessions` show no session at `cwd`. If Claude Code refuses the start, the command
   fails with its message and can be rerun after the fix.

**See, open and answer.** `claude agents` lists the writers by item name and shows which are waiting.
`claude attach <background_id>` opens one in the current terminal. Scribe shows a recorded session
that it can't open.

**Permissions.** The writer uses `claude_code` flags and the owner's own settings; Phalanx adds none.
A permission prompt waits, listed as `blocked`, until the owner attaches and answers it. An untrusted
repository is refused, as under [Folder trust](#folder-trust).

**Limits:**

- The sessions run under Claude Code's background service, which supplies most of their environment.
  `PATH` comes from the start command, but other variables set there may not reach the writer.
- Shutdown stops the sessions. A session that has finished its turn and been unattached for an hour
  may have its process stopped. Both keep the conversation, and the owner continues it with
  `claude attach <background_id>`. Don't use `claude --resume <session UUID> --bg`: if the session is
  still running, it starts a copy in the same worktree.
- Phalanx [stops finished writers](#close-finished-writers) itself; `claude stop <background_id>` stops one by
  hand and keeps its worktree. Don't use `claude rm` or delete a
  writer in `claude agents` before the [cleanup checks](../phalanx/prompts/cleanup.md#creator-owned-cleanup)
  pass: Claude Code documents that deletion can remove a session's worktree.

## Close finished writers

Every `shift wake` closes this host's sessions of writers whose execution completed, including
those of this Captain's ended Claude Code predecessors. `phx shift claude-close --captain <ID>` does
the same on its own, for example on cleanup-only wakes. Phalanx never removes their worktrees or
transcripts. Desktop app sessions are listed for the Captain to archive, because the CLI can't call
app tools.

A session is closed or listed only if all of these hold; anything else, or anything unknown, keeps it open:

- Its exact execution is `completed`, its writer binding is retired and no Captain uses the session.
- Its transcript on this host starts with a Phalanx writer kickoff.
- Claude Code lists one client for it, that process's command line names the session, and it has
  been idle for two minutes.
- The [preservation check](../phalanx/prompts/cleanup.md#creator-owned-cleanup) passes: nothing
  uncommitted or unpushed.

| Writer | How it closes |
| --- | --- |
| Terminal, Windows | The window gets the same request as its close button, only if it is a Windows Terminal window with one tab and one pane, or a classic console window, and runs nothing but this session and its launcher |
| Terminal, macOS and Linux | The client gets the hangup signal (`SIGHUP`) that closing a terminal sends; no other tab is touched. The window closes if the terminal is set to close when its command ends. Not run on a live host |
| Background session | `claude stop`, never `claude rm`, which can delete the worktree |
| Desktop app | Listed in `to_archive`; the Captain [archives it](#archive) in the app |
| Already closed | Only the receipt is recorded |

The result is `finished_writers`. `closed` lists the receipts recorded. `to_archive` lists finished
app sessions on every wake until the Captain records a result, each with its `worktree` and, while
the app still runs it, its `app_session_id`. `kept_open` gives each remaining session's reason:

- Busy, recently active or unrecognized sessions are checked again on the next wake, without a flag.
- Unsaved work, or a window that can't be closed safely, is also recorded as `blocked` and flagged
  once. Save the work, or close that window by hand; the next wake then records it.
- `next_wake` counts sessions left for later because one wake spends only about 40 seconds here.

Claude Code's client list is undocumented. If a future version changes it, sessions stay open with
a reason.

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
3. It wakes itself as described in [Scheduled wakes](#scheduled-wakes) and
   [matches its timer](#match-the-wake-timer) to the server's `next_wake`. Keep the app running.
   Check `CronList` after reopening the app or the session.

To move from a live terminal Captain, run the ordinary
[handoff](../phalanx/prompts/captain.md#ending-a-shift) there, give its `kickoff` to the new app
session and let it register with `--parent`. Set `claude_code_launch` once the app Captain is
registered. Confirmed terminal writers keep their sessions, bindings and worktrees. Settle
unconfirmed launches before the handoff; if one remains, either mode finds its session by nonce.

### Open the dashboard

After its first wake's work, an app Captain may show Scribe in the app's browser pane. This is
optional: skip it if it would need a permission prompt, and never use desktop or computer control.

1. List the pane's open tabs (`tabs_context`). Reuse one already showing the dashboard or its
   sign-in page; otherwise open status's `dashboard_url` unchanged with `preview_start`.
2. Bring that tab forward with `show_pane`, if the app offers it.
3. If the page asks for sign-in, tell the owner once and continue the wake. Never enter credentials,
   sign in for the owner or put a token in the URL. The owner signs in directly in the pane.

If the browser tools are missing, fail or are refused, give the owner the link and continue the wake;
don't retry. A terminal Captain always gives the link.

### Recover an app Captain

Use `claude_code_launch: "app"` in the Captain's shift config. Keep its own
[session wake](#match-the-wake-timer), run the OS keeper every ten minutes as the signed-in user,
and set up an hourly **local Desktop scheduled task** on the Captain directory. Use the
same shift command and Claude Code configuration directory for both. The scheduled task is a check on the existing Captain; it
never registers as a Captain itself.

In the Captain's shift config, set `claude_code_app_captain` to an object with `session_id`
from that Captain's `CLAUDE_CODE_SESSION_ID` and `app_session` from the **same session's**
`CLAUDE_CODE_HOST_SESSION_ID`. Optionally set `app_link` to the link native session discovery
reports for that local ID. Copy the two IDs from inside the existing Captain. Update this
binding from the successor after a handoff.

Give the local task these instructions, substituting the Captain's configured keeper command:

> Run `phx shift --config captain-claude.json claude-captain --keeper`. Only act on a
> `wake_candidate` or `reopen_candidate`. Use native session discovery to identify the exact
> existing session by the `app_session` in the result. For a `reopen_candidate`, if the
> installed Desktop offers its native open-existing-session tool, ask it to open that exact
> session in split view. Leave an approval card for the owner and stop on a refusal. Once
> opened, check the session again. If Desktop resumed interrupted work, let it finish.
> For either candidate, send its `message` through native cross-session messaging only when
> the exact session is reachable, idle, and clear of approval prompts. Check the task's run
> history and attempt each action at most once per Captain ID and heartbeat timestamp.
> If native discovery definitively cannot reach that exact bound session or the app refuses
> recovery, run the same keeper command with `--app-recovery-refused <captain_id> <heartbeat_at>`
> from the candidate. Do not report a busy session, pending approval, unavailable API or
> uncertain action history as a refusal. Leave the session alone in those cases.
> Never call `start_session`, open a terminal, or change approvals or permission mode.

Anthropic documents that Desktop can message a reachable Code session and that an idle Claude
Code session starts a turn on delivery. Permissions still apply. Desktop local tasks survive
an app restart and can run once to catch up when the app opens. Each task run starts its own
session, so the recovery task should only use the existing Captain as the message target.
[Desktop messaging](https://code.claude.com/docs/en/desktop#message-and-manage-other-sessions) ·
[Cross-session delivery](https://code.claude.com/docs/en/cross-session-messaging#message-delivery) ·
[Desktop local schedules](https://code.claude.com/docs/en/desktop-scheduled-tasks#missed-runs)

Desktop v8.23656.0 and later documents opening another local session in split view from a local
session, with an approval card in some permission modes. Opening can resume work interrupted
when Desktop quit. An app-local task can check for a missed wake once Desktop has restarted.
The OS keeper has no documented interface to invoke the native session tool while Desktop
is closed. The separate `claude --desktop --resume` flow is documented for CLI-originated
sessions. The app audit verified that native discovery can return a session link. Recovery
coverage here uses synthetic sessions. [Desktop session reopening](https://code.claude.com/docs/en/desktop#ask-claude-to-open-another-session) ·
[Desktop CLI handoff](https://code.claude.com/docs/en/desktop#move-a-cli-session-into-desktop) ·
[App audit](pilots/claude-code-audit.md#desktop-app-sessions-2027-01-01)

If the OS keeper confirms the exact client process stopped, or the local task reports a refusal
for the current stale heartbeat, the keeper adds one
**Captain app recovery** notice in Scribe, with the session UUID and the message to send after
reopening that Code session, under **No Captain is running** whenever work or a problem is
waiting. If a reconciler notification command is configured, it also
receives the notice. A later pass clears the notice once the Captain is live, ended, stopped
under the charter, or has a successor. The keeper leaves an API outage, a pending launch,
and a session with recent activity alone. If the process is unknown, the local task can only
proceed with the app's own evidence that the exact session is reachable and idle.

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

To dispatch unattended without terminal windows, use [`background`](#background-writers) instead;
those writers don't appear as sessions the app started.

### Messages and permissions

Message a writer with `SendMessage`, using its name from `ListAgents`. Terminal and app sessions on
the same computer are both listed. A session in a different permission mode can hold or drop the
message and nothing reports back from an app session, so check the writer's Phalanx progress rather
than assuming delivery. The owner chooses the app's permission mode.

### Archive

On each wake the Captain archives the finished writers listed in `finished_writers.to_archive`, as
the [cleanup prompt](../phalanx/prompts/cleanup.md#creator-owned-cleanup) describes. You don't need to
approve each one. Archived sessions stay in the app's Archived list and can be reopened.

**Known limit: ignored files.** The app's tool says archiving cleans up the session's worktree by
default and can delete files that Git ignores. In
[the test](pilots/claude-code-audit.md#archiving-finished-app-writers-2027-01-02), worktrees that
Phalanx had prepared were still there minutes later, with their ignored files. A later cleanup by the
app isn't ruled out. Committed work is safe because the preservation check requires a clean, pushed
worktree, but that check doesn't look at ignored files. Don't keep anything you need only in one.

Keep **Auto-archive sessions after PR merge or close** and **Archive inactive sessions** off in the
app's Code settings. They act on the PR or on inactivity alone, so they could archive a writer before
its Phalanx execution completes or its work is checked, and they leave no Phalanx receipt.

The app also archives finished side sessions along with the session that started them. So don't
archive an app Captain while writers it started are still open.

For another Captain or helper with no Git worktree, call `archive_session` once after the
[creator-owned cleanup](../phalanx/prompts/cleanup.md#creator-owned-cleanup) checks pass and the
owner has agreed to archive that session, which the tool requires. Pass its local ID, and record
the result under the transcript UUID.
