# Claude Code runtime audit

This audit checks whether Phalanx works with Claude Code as both Captain and writer runtime.
It covers every Captain and writer path in the direct-session contract. Evidence cites the
audited base `be986bc8` (file:line). Fixes keep one adapter per runtime and add no runtime
preference to core.

**Result:** Claude Code can now follow the same stage and recovery contract in contract tests.
PH-23 stays open for Claude Code until a live pilot verifies the assumptions listed under
[Live pilot](#live-pilot-to-close-ph-23).

## Findings

| Finding | Path | Copilot-app or Codex assumption (base evidence) | Effect on Claude Code | Fix |
| --- | --- | --- | --- | --- |
| 1 | Registration (`shift start --session-ref`) and session aliases | `phalanx/session_links.py:8` knew only `ghapp://sessions/` and `codex://threads/`; `server/internal/application/sessions.go:17` likewise | A Claude Code Captain's bare UUID was recorded as non-native | Added `claude-code://sessions/` on both sides |
| 2 | Current Captain, delegated intake | `server/internal/application/captains.go:534` returns no Captain for non-native references; `phalanx/charter.py:156` rejects an unprefixed `captain_session` | `shift current` and charter intake failed for a Claude Code Captain | Fixed by finding 1; the end-to-end test resolves the Captain |
| 3 | Registry removal and binding scope | `captains.go:59`, `:71` and `:267` require native identity | Ended Claude Code registrations could not be removed by native evidence | Fixed by finding 1 |
| 4 | Scribe session links | `sessions.go:36` and `:85` turn every native prefix into an app link | Claude Code has no openable session URL | Added a `linkable` flag; Claude Code sessions show "recorded session; this runtime has no openable session link" |
| 5 | Writer launch readiness | `phalanx/shift.py:90` requires `session_workspace` unless the runtime is `codex` | Captain mapping reported Claude Code runners as not configured | Path-launched runtimes (`codex`, `claude-code`) share one set (`session_links.PATH_LAUNCHED`) |
| 6 | Writer launch and kickoff | Copilot uses `create_session`; Codex uses `phalanx/codex_threads.py:81` over app-server JSON-RPC. Neither exists in Claude Code | No way to start or recover a Claude Code writer | New adapter `phalanx/claude_code.py` and `shift claude-writer` (below) |
| 7 | Wake and heartbeat inventory, compaction counting | Inventory comes from app session tools or `codex_threads`; `phalanx/prompts/captain.md:68` needs a verified `--compaction-count` | No inventory or compaction source | `shift claude-sessions` reads local transcripts, including `compact_boundary` counts |
| 8 | Owner-config validation | `phalanx/charter.py:58` validates only `codex_app_server` argv | Claude Code commands were unchecked | The same argv check covers `claude_code` and `claude_code_terminal` |
| 9 | Writer usage | `phalanx/usage_collection.py:12` sources only `codex` and `copilot-app`; `phalanx/work_cli.py:242` and `:316` accept only a Copilot row; `phalanx/prompts/copilot-usage-query.md:1` needs the app's `session_store_sql` tool | Claude Code writers could only submit hand-built `--file` snapshots | `work usage --claude-code` reads the confirmed session transcript |
| 10 | Captain usage finalization | `phalanx/shift_cli.py:174`-`:190` and `:233`; `server/internal/application/usage.go:46` backfills `copilot-app` only (`server/internal/sqlstore/usage.go:36`) | Provisional Claude Code usage would never be finalized | `shift usage --claude-code`; backfill now covers a runtime list |
| 11 | Usage provider and capability text | `phalanx/quota.py:37` maps no Claude provider; `server/internal/application/usage_projection.go:144` lists only two runtimes | Usage showed an unknown provider and no capability note | `anthropic` provider and a Claude Code capability note |
| 12 | Questions, owner decisions, progress and results | All go through `work question`/`progress`/`result` over HTTP | None found: runtime-neutral | Covered by the shared contract tests |
| 13 | Archive check | `phalanx/shift_archive.py:14`-`:19` records outcomes neutrally; `phalanx/prompts/cleanup.md:30` archives Copilot writers only | No native archive in Claude Code | Documented as refused, like Codex; record the refusal |
| 14 | Prompt texts | `phalanx/prompts/worker.md:183`-`:187`, `cleanup.md:95`, `intake.md:11`-`:12` and `captain.md:157` name only Copilot or Codex mechanisms | Claude Code sessions had no instructions | Each prompt now names the Claude Code mechanism |
| 15 | Docs | `docs/direct-path.md:328` capability table had two runtime columns; README had no runtime mapping | No operator guidance | Added [docs/claude-code.md](../claude-code.md) with a capability mapping and steps, linked from the direct-path guide; added a usage section and a README runtime table |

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

## Remaining gaps and proposed follow-up items

Each item below needs a live Claude Code session. They are intentionally not implemented from
assumptions.

1. **Live Claude Code pilot (closes PH-23 for Claude Code).**
   Acceptance: a Claude Code Captain registers, wakes and launches two writers through
   `shift claude-writer`. Each writer reaches a merged PR with a confirmed binding, and
   `shift claude-sessions` reports its session and compactions. `work usage --claude-code`
   records nonzero tokens, and finalization clears `usage_backfill`. Any adapter mismatch is
   fixed with a regression test.
2. **Captain wake automation.** Claude Code has no verified recurring session automation.
   Acceptance: document and pilot a visible, owner-approved wake (an in-session bounded wait
   loop or an OS scheduler that resumes the same session). Record the measured wake interval,
   with no headless runs.
3. **Keeper and successor launch.** Acceptance: a keeper starts
   `claude --session-id <new UUID>` in a visible terminal with the keeper or `shift handoff`
   kickoff. It registers that UUID without duplicating a live Captain, and the
   creation-recovery rules hold after a restart.
4. **Transcript format guard.** Acceptance: pin the Claude Code version observed in the pilot.
   Fail closed with an actionable reason when the `projects/` layout, `sessionId`, `cwd`,
   `message.usage` or `compact_boundary` fields change. Add fixtures from real (redacted)
   transcripts.
5. **Subagent usage.** Acceptance: if Claude Code stores subagent transcripts separately,
   include them only when they are provably owned by the writer session, or keep excluding
   them with the reason shown in usage.
6. **Archive and rename.** Acceptance: if a supported Claude Code archive or rename command
   exists, add it behind the existing archive-check contract. Otherwise keep the recorded
   refusal.

## Live pilot to close PH-23

Claude Code is not installed on the owner's machine (`claude` is not on `PATH` and there is no
`~/.claude`). Closing PH-23 for Claude Code needs the owner to:

1. Install the Claude Code CLI and confirm `claude --version` runs in a terminal.
2. Sign in with an Anthropic account or API key that is allowed to run Captain and writer
   sessions, and accept the usage charges.
3. Choose writer permission flags for the `claude_code` argv (for example a `--permission-mode`),
   or decide to approve prompts in each writer terminal.
4. Optionally set `claude_code_terminal` so Phalanx can open visible writer terminals.

The pilot itself is follow-up item 1. It is not required to merge this adapter.
