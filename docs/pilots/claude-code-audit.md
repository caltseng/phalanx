# Claude Code runtime audit

This audit checks whether Phalanx works with Claude Code as both Captain and writer runtime.
It covers every Captain and writer path in the direct-session contract. Evidence cites the
audited base `be986bc8` by file and symbol or section. Fixes keep one adapter per runtime
and add no runtime preference to core.

**Result:** Claude Code can now follow the same stage and recovery contract in contract tests.
A live Captain has since run [scheduled wakes](#live-captain-wakes-2027-01-01). PH-23 stays open
for Claude Code until the rest of the [live pilot](#live-pilot-to-close-ph-23) is demonstrated.

## Findings

| Finding | Path | Copilot-app or Codex assumption (base evidence) | Effect on Claude Code | Fix |
| --- | --- | --- | --- | --- |
| 1 | Registration (`shift start --session-ref`) and session aliases | `PREFIX` in `phalanx/session_links.py` knew only `ghapp://sessions/` and `codex://threads/`; so did `nativePrefixes` in `server/internal/application/sessions.go` | A Claude Code Captain's bare UUID was recorded as non-native | Added `claude-code://sessions/` on both sides |
| 2 | Current Captain, delegated intake | `CurrentCaptain` in `server/internal/application/captains.go` returns no Captain for non-native references; `delegated_intake` in `phalanx/charter.py` rejects an unprefixed `captain_session` | `shift current` and charter intake failed for a Claude Code Captain | Fixed by finding 1; the end-to-end test resolves the Captain |
| 3 | Registry removal and binding scope | `RemoveCaptain` in `server/internal/application/captains.go` requires native identity for session evidence; `captainsMatchingSession` matches opaque references for activity and checks runtime scope for native references | Ended Claude Code registrations could not be removed by native evidence | Fixed by finding 1 |
| 4 | Scribe session links | `parseSessionReference` and `sessionTarget` in `server/internal/application/sessions.go` turn every native prefix into an app link | Claude Code has no openable session URL | Added a `linkable` flag; Claude Code sessions show "recorded session; this runtime has no openable session link" |
| 5 | Writer launch readiness | `_mapping_block` in `phalanx/shift.py` requires `session_workspace` unless the runtime is `codex` | Captain mapping reported Claude Code runners as not configured | Path-launched runtimes (`codex`, `claude-code`) share one set (`session_links.PATH_LAUNCHED`) |
| 6 | Writer launch and kickoff | Copilot uses `create_session`; Codex uses `open_worker_thread` in `phalanx/codex_threads.py` over app-server JSON-RPC. Neither exists in Claude Code | No way to start or recover a Claude Code writer | New adapter `phalanx/claude_code.py` and `shift claude-writer` (below) |
| 7 | Wake and heartbeat inventory, compaction counting | Inventory comes from app session tools or `codex_threads`; “Authority and shift lifetime” in `phalanx/prompts/captain.md` needs a verified `--compaction-count` | No inventory or compaction source | `shift claude-sessions` reads local transcripts, including `compact_boundary` counts |
| 8 | Owner-config validation | `load_config` in `phalanx/charter.py` validates only `codex_app_server` argv | Claude Code commands were unchecked | The same argv check covers `claude_code` and `claude_code_terminal`; arguments after the executable may be empty |
| 9 | Writer usage | `SOURCES` in `phalanx/usage_collection.py` lists only `codex` and `copilot-app`; `configure_work_parser` and `run_work` in `phalanx/work_cli.py` accept only a Copilot row for native usage; the query in `phalanx/prompts/copilot-usage-query.md` needs the app's `session_store_sql` tool | Claude Code writers could only submit hand-built `--file` snapshots | `work usage --claude-code` reads the confirmed session transcript |
| 10 | Captain usage finalization | See `configure_shift_parser` and `_usage_command` in `phalanx/shift_cli.py`. `usageBackfillFilter` in `server/internal/application/usage.go` selects only `copilot-app`, and `usageBackfill` in `server/internal/sqlstore/usage.go` filters on that runtime | Provisional Claude Code usage would never be finalized | `shift usage --claude-code`; backfill now covers a runtime list |
| 11 | Usage provider and capability text | `provider_for` in `phalanx/quota.py` maps no Claude provider; `usageProjection` in `server/internal/application/usage_projection.go` lists only two runtimes | Usage showed an unknown provider and no capability note | `anthropic` provider and a Claude Code capability note |
| 12 | Questions, owner decisions, progress and results | All go through `work question`/`progress`/`result` over HTTP | None found: runtime-neutral | Covered by the shared contract tests |
| 13 | Archive check | `archive_status` and `archive_result` in `phalanx/shift_archive.py` handle outcomes neutrally; “Creator-owned cleanup” in `phalanx/prompts/cleanup.md` limits archiving an idle writer without a separate stop to completed Copilot App writers | No native archive in Claude Code | Documented as refused, like Codex; record the refusal |
| 14 | Prompt texts | “Usage at publication or delivery” in `phalanx/prompts/worker.md`, “Non-blocking Copilot App usage backfill” in `phalanx/prompts/cleanup.md`, “Own intake” in `phalanx/prompts/intake.md` and “Every wake” in `phalanx/prompts/captain.md` name only Copilot or Codex mechanisms | Claude Code sessions had no instructions | Each prompt now names the Claude Code mechanism |
| 15 | Docs | The “Runtime capabilities” table in `docs/direct-path.md` had two runtime columns; `README.md` had no runtime mapping | No operator guidance | Added [docs/claude-code.md](../claude-code.md) with a capability mapping and steps, linked from the direct-path guide; added a usage section and a README runtime table |

The dashboard already labels `claude-code` (`server/assets/operator-format.js`).
The shared test fixtures used `any-runtime`, so core stage logic had no runtime preference.

## Adapter design

- **Session reference:** `claude-code://sessions/<UUID>`, where the UUID is the value passed to
  `claude --session-id`. A Captain registers with `shift start --session-ref <UUID>`.
- **Writer identity:** the writer session ID is a UUIDv5 derived from the writer nonce. Launch
  recovery reads exactly one transcript and never needs to search for the session.
- **Kickoff:** staged as `phalanx-kickoff.md` in the item's Git directory beside the scoped
  credential. The launch prompt is a single terminal-safe line that names the nonce and tells
  the session to read that file.
- **Launch:** `shift claude-writer --captain <ID> --launch <file>` returns `not_started`,
  `pending`, `starting` or `confirmed`. It never runs a headless `claude -p`. If the operator
  sets `claude_code_terminal` (for example `["cmd", "/c", "start", ""]`), it opens a visible
  terminal; otherwise it returns the argv to start. A staged kickoff without a transcript
  returns `pending` until the Captain verifies there is no terminal and passes `--restart`.
- **Inventory:** `shift claude-sessions` reads
  `<CLAUDE_CONFIG_DIR or ~/.claude>/projects/<cwd with non-alphanumerics replaced by ->/<ID>.jsonl`.
  It rejects transcripts whose records name a different `cwd`.
- **Usage:** sums `input_tokens`, `output_tokens`, `cache_read_input_tokens` and
  `cache_creation_input_tokens` once per assistant `message.id`, within writer ownership. It
  reports no credits and excludes separate subagent transcripts. Snapshots stay provisional
  until the Captain finalizes them through `ended_at`.

## Tests

`tests/test_claude_code.py` reruns the shared writer stage, capacity, delivery, steering and
shift recovery suites with `RUNTIME="claude-code"` and a `claude-code://sessions/` Captain.
It also covers adapter units (identity, transcript parsing, compactions, usage deduplication,
inventory) and an end-to-end Captain flow: registration, current lookup, every launch state,
inventory, provisional usage, backfill and finalization. On the Go side,
`TestClaudeCodeSessionsAreNativeButUnlinked` covers identity and link behavior.

## Live Captain wakes (2027-01-01)

On Windows with Claude Code 2.1.356, a registered Captain created a recurring `*/5 * * * *` task
in its visible session. Times are the `scheduled_task_fire` records in its local transcript:

| Wake (UTC) | Seconds since previous wake |
| --- | --- |
| 17:41:29.728 | – |
| 17:46:14.810 | 285.1 |
| 17:51:45.007 | 330.2 |
| 17:56:30.089 | 285.1 |
| 18:01:15.206 | 285.1 |
| 18:06:00.296 | 285.1 |

- The 285-second interval matches the documented 4 minutes 45 seconds.
- The 330-second interval is a wake held by a busy turn: it fired within 0.1 seconds of that
  turn ending, and later wakes were timed from it.
- `CronCreate` reported a 30-day expiry, matching the
  [documentation](https://code.claude.com/docs/en/scheduled-tasks). It also said the task "dies
  when Claude exits", while the documentation says resuming restores it. Until a live resume
  settles this, check `CronList` after every resume.

This sample covers about 25 minutes. Closing, resuming and expiry are documented in
[Scheduled wakes](../claude-code.md#scheduled-wakes) but were not exercised, nor was missed-wake
recovery or the sleep loop.

The same Captain then launched Claude Code writers. The writer that recorded this section had a
confirmed binding, but when it was written no Claude Code writer had been observed through a
merged PR, so writer acceptance stays open.

## Folder trust (2027-01-01)

With Claude Code 2.1.356 on Windows, the shared `worktrees` folder and one checkout were trusted.
The first writer for a different repository opened but recorded no transcript, and its checkout had
no trust entry. The prompt itself wasn't observed. This fits the documented rule that a worktree
uses its main checkout's answer and a parent folder's answer doesn't cover a repository inside it;
see [Folder trust](../claude-code.md#folder-trust). The earlier `worktrees_trust` check read the
wrong folder and was replaced by one answer per mapped checkout.

`shift claude-captain` is covered by synthetic tests only. Starting and resuming a real Captain with
it still needs a live run.

## Desktop app sessions (2027-01-01)

The owner asked for Claude Code Captains and writers to run as desktop app sessions. One read-only
probe was started from an app session on Windows with Claude Code 2.1.355.

**Observed in the probe:**

- `start_session` refused `C:/...` as another spelling of the folder and accepted `C:\...`.
- It returned a `local_<UUID>` ID. The transcript had a different UUID, in the usual `projects`
  folder, and the existing reader returned its directory and nonce.
- The first message held the background text, then the prompt, then a note the app added.
- `list_sessions` returned the local ID, directory, `auto` permission mode and a `claude://` link.
- `archive_session` archived the probe. Its folder wasn't a Git worktree, so this says nothing
  about worktree removal.

**Observed from a terminal writer session:** `ListAgents` listed both terminal sessions and a
session marked as Claude Desktop. No message was sent.

**Observed in another app session:** `preview_start` opened the hosted dashboard in the browser pane
and `show_pane` brought it forward. The page then asked for sign-in.

**Stated by the app's own instructions, not exercised:** a start is refused on a turn begun by
another session's message or an automated event.

**Covered only by synthetic tests:** start arguments, nonce recovery, both IDs, a refused start,
the terminal fallback and a terminal-to-app Captain handoff.

**Still needs a live app Captain.** Record each result here, separately from the merge:

| Check | Result |
| --- | --- |
| Captain registers and wakes every 5 minutes from `CronCreate` | Not run |
| First wake and handoff successor each show the dashboard in the browser pane, reusing an open tab | Not run |
| Owner-begun turn starts a writer that reaches a merged PR, and Scribe's link opens it | Not run |
| Scheduled wake calls `start_session`: exact outcome | Not run |
| `app-or-terminal` starts the terminal writer after a refusal | Not run |
| Captain and writer exchange a message | Not run |
| Terminal Captain hands over with a live writer | Not run |
| Archiving a session at a disposable Git worktree that the app didn't create keeps the worktree and its ignored files | [Kept in the minutes after archiving](#archiving-finished-app-writers-2027-01-02); later cleanup not checked |

## Closing finished writers (2027-01-02)

Run on Windows with Claude Code 2.1.356 and Windows Terminal, in disposable worktrees of this repository:

| Check | Result |
| --- | --- |
| Close request to the window of an idle terminal session started through a launcher script | The client, launcher and client record were gone within a second; transcript and worktree kept |
| Same request without naming the launcher | Refused: the window ran another program |
| Inspecting a Claude session in the desktop app's own terminal pane | Refused: not a recognized terminal window |
| Listing the consoles of a window with a split tab and a second tab that was never shown | All three were found; the close check refuses that window |
| `claude stop` on an idle background session, whose command line named its full session ID | Process and client record gone; conversation, transcript and worktree kept. A second stop also succeeded |
| Archiving a desktop app session at a disposable worktree | Not run in this pilot; [finished writers were archived](#archiving-finished-app-writers-2027-01-02) later that day |

**Not run:** closing a real session on macOS or Linux, and a complete Phalanx writer closed by a live
Captain's wake.

## Archiving finished app writers (2027-01-02)

The app's archive tool says that it cleans up the session's worktree by default and can delete ignored
files for good. Whether that applies to a worktree the app didn't create was unknown, so Phalanx first
left app sessions open. The owner then asked for finished sessions to be cleaned up.

At about 12:24Z on Windows, an app Captain ran `shift archive-check` for 16 finished writers in
worktrees that Phalanx had prepared. All passed. It called `archive_session` on each and recorded
`archived`.

| Checked afterward | Result |
| --- | --- |
| The app's own session list | All 16 are marked archived and no longer running |
| Worktrees, about 9 minutes later | All 16 are on disk with no tracked file missing |
| Ignored files, at the same time | Four still hold some: 1,551, 1,136, 1 and 1 files. They weren't counted before archiving, so a partial loss would not show |
| A delayed cleanup by the app, hours or days later | **Not checked** |
| The wake listing sessions and a Captain archiving from that list | **Not run live**; synthetic tests only |
| macOS and Linux | **Not run** |

So app writers are now archived after the preservation check, and losing ignored files stays a
[known limit](../claude-code.md#archive).

## Unattended writers without a window (2027-01-02)

Two candidates were compared on Windows with Claude Code 2.1.356. `claude --bg` was run in disposable
worktrees of this repository. App scheduled tasks were **not run**: the writer doing this pilot ran in a
terminal, without the app's tools. Their column comes only from the
[documentation](https://code.claude.com/docs/en/desktop-scheduled-tasks).

| Question | `claude --bg` (observed unless noted) | App scheduled task (documented only) |
| --- | --- | --- |
| Starts from a scheduled wake | Yes: a `CronCreate` wake in another session ran the start command and the new session worked | Runs on its own schedule while the app is open and the computer is awake. Claude can create a one-time task from a local app session; whether a wake turn may do so: not tested |
| Runs in the prepared worktree | Yes. It edited there and created no worktree of its own | Runs in the chosen local folder; a separate worktree is optional |
| Transcript UUID that Phalanx can confirm | Yes, but not a chosen one: `--session-id` is ignored with a warning. The existing nonce search found the transcript | Not stated |
| Where the owner sees, opens and answers it | `claude agents` and `claude attach <id>`, in a terminal. Visibility in the app wasn't checked | A session in the app's **Scheduled** list |
| Permissions | Used the owner's default mode (`auto`). With `--permission-mode manual`, a write waited as `blocked` / `permission prompt` and no file was written. An untrusted repository was refused with exit code 1 | Each task has its own mode and saved approvals |
| Limits | `PATH` from the start command reached the session, but another variable set there didn't; `gh` was found and the runner token was present, as in terminal writers. Documented: shutdown stops sessions, and idle ones may be stopped after an hour | Each run starts a few minutes late; a run missed during sleep is caught up at most once |
| Stop and remove | `claude stop` and `claude rm` both kept a worktree that Claude Code didn't create | Deleting a task archives its sessions |

**Result:** `claude --bg` is available as [`claude_code_launch: background`](../claude-code.md#background-writers).
App scheduled tasks aren't used: each writer would need its own task, and the owner must confirm
that use before Phalanx dispatches with them.

The start code was run live through the real client and asks Windows for no console window; nobody
watched the screen to confirm that none flashed. **Not run:** a complete Phalanx writer in this
mode through a merged PR, macOS and Linux, and recovery after a restart or an idle stop.

## Remaining gaps and proposed follow-up items

Each item below needs evidence from a live Claude Code session. They are intentionally not
implemented from assumptions.

1. **Live Claude Code pilot (closes PH-23 for Claude Code).**
   Acceptance: a Claude Code Captain registers, wakes and launches two writers through
   `shift claude-writer`. Each writer reaches a merged PR with a confirmed binding, and
   `shift claude-sessions` reports its session and compactions. The [usage commands](../usage.md)
   record nonzero tokens and finalization clears `usage_backfill`. Fix adapter mismatches with
   regression tests.
2. **Captain wake automation.** The in-session scheduled task is
   [documented](../claude-code.md#scheduled-wakes) and its interval
   [measured](#live-captain-wakes-2027-01-01), with no headless runs. Remaining: observe a wake
   after closing and resuming the Captain session, and a missed-wake recovery.
3. **Keeper and successor launch.** [Implemented](../claude-code.md#keep-it-running) and covered by
   synthetic tests only. Remaining: on a live host, observe one shift handoff that reaches `ready`,
   one keeper resume after closing the Captain's terminal, and the schedule on each supported OS.
   On Windows with Claude Code 2.1.356, each open client had a `sessions/<PID>.json` record with
   `sessionId`, `pid` and `procStart`. What a crash or a normal exit leaves behind wasn't observed.
4. **Transcript format guard.** Acceptance: pin the Claude Code version observed in the pilot.
   Fail closed with an actionable reason when the `projects/` layout, `sessionId`, `cwd`,
   `message.usage` or `compact_boundary` fields change. Add fixtures from real (redacted)
   transcripts.
5. **Subagent usage.** Acceptance: if Claude Code stores subagent transcripts separately,
   include them only when they are provably owned by the writer session, or keep excluding
   them with the reason shown in usage.
6. **Archive and rename.** Completed terminal and background writers are
   [closed automatically](../claude-code.md#close-finished-writers). Remaining: archive app sessions
   if [the open check](#closing-finished-writers-2027-01-02) passes, and add a rename command if one exists.

## Live pilot to close PH-23

The pilot host now has Claude Code installed and signed in, and its Captain registers and wakes.
Closing PH-23 for Claude Code still needs follow-up item 1: two writers launched through
`shift claude-writer` that each reach a merged PR, with session, compaction and finalized usage
evidence. It also needs the remaining wake evidence in item 2 and a check of session cleanup.
