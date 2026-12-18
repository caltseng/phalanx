# Claude Code runtime

Claude Code runs Phalanx Captains and writers as visible terminal sessions that open by
worktree path, like the [Codex launcher](codex-launch.md). The shared stage and recovery
contract is unchanged. The adapter is covered by contract tests, but no live Claude Code pilot
has run yet; see the [Claude Code audit](pilots/claude-code-audit.md) for remaining gaps.

## Configuration

Set the shift config's `runtime` to `claude-code`. `session_workspace` is not needed.

- Optional `claude_code` is the Claude Code client argv that `shift claude-writer` starts.
  Default: `["claude"]`. Writer permission flags, such as `--permission-mode`, are the owner's
  trust decision.
- Optional `claude_code_terminal` is an argv prefix that opens a new visible terminal and runs
  the rest of its arguments in the current directory, such as `["cmd", "/c", "start", ""]` on
  Windows. Without it, `shift claude-writer` returns the command to start instead.

`shift start` records a UUID session reference as `claude-code://sessions/<UUID>`. It scopes
the identity but has no openable link, so Scribe shows it as a recorded session.

## Runtime capabilities

This maps each row of the [runtime capabilities](direct-path.md#runtime-capabilities) table.

| Capability | Claude Code (pilot pending) |
| --- | --- |
| Shift config `runtime` | `claude-code` |
| Optional shift config `account` | Operator-chosen account label |
| Worker workspace (`session_workspace`) | Not needed; workers open by worktree path |
| Native session ID for `--session-ref`/`--session-id` | The session UUID it was started with (`claude --session-id`), confirmed by its transcript |
| Start a visible worker session with the kickoff | [`shift claude-writer`](#launch-a-writer) |
| Inspect a session's kickoff and list the full inventory | `shift claude-sessions` reads local transcripts at the item worktrees: session ID, writer nonce from the first message, timestamps and compactions. Absence is only proved for the configured Claude Code directory |
| Autonomous mode for workers | Owner-chosen `claude_code` argv (such as a `--permission-mode`) or Claude Code permission settings; otherwise writers stop at permission prompts, visibly |
| Recurring Captain wake on its own chat | **Limitation:** no verified native session automation. After each wake the Captain runs a bounded wait (at most its shell timeout) in its own visible session, then wakes again |
| Early wake when a worker goes idle | **Limitation:** none; only the Captain's own wake loop |
| Scheduled keeper that starts a fresh run | **Limitation:** none verified. An OS scheduler may open a visible terminal running `claude` with the keeper prompt; never a headless `claude -p` run |
| Keeper starts a Captain with its own wake | **Limitation:** start `claude --session-id <new UUID>` in a visible terminal with the keeper kickoff and register that UUID |
| Ending Captain starts its successor | **Limitation:** as for the keeper, with `shift handoff`'s kickoff |
| Rename a session | **Limitation:** no verified rename; Phalanx records keep the session name |
| Creator archive | **Refused:** no native archive. After preservation checks, the creator may close the terminal; record the refusal and notify the owner once |
| Repository trust gate | Claude Code asks whether to trust each new folder at first start. The owner answers in the writer's terminal unless their version inherits trust from the `worktrees` folder (verify in the pilot) |
| Open the operator dashboard | Give the owner the link |
| Provider exhaustion | The Captain checks the stopped writer's last turn in its local session JSONL for the assistant API error listed under [Report provider exhaustion](work-items.md#report-provider-exhaustion). An idle terminal, a generic HTTP error or a normal turn stopping is not evidence on its own. |
| Writer usage | `work usage --claude-code` at publication or delivery; the Captain finalizes with `shift usage --claude-code` from `usage_backfill` ([usage](usage.md)) |
| Cumulative compactions for `--compaction-count` | `compaction_count` from `shift claude-sessions --cwd <Captain directory>` for the Captain's own session ID |

## Start a Captain

1. Start the Captain in a visible terminal with a fresh UUID, for example
   `claude --session-id <UUID>`, and ask it to print `phx shift prompt captain` and follow it.
   Its first wake registers it with `shift start --session-ref <that UUID>`.
2. Wake the Captain every 5 minutes from its own session: after each wake it runs a bounded
   wait such as `sleep 300` (PowerShell `Start-Sleep 300`) through its shell tool, then the
   wake prompt. Read `compaction_count` for its own ID from
   `shift claude-sessions --cwd <Captain directory>` when it heartbeats.

## Launch a writer

1. The Captain saves `shift launch`'s JSON outside the worktree and runs
   `shift claude-writer --captain <ID> --launch <file>`.
2. The session ID is derived from the writer nonce, so reruns find the same transcript. The
   kickoff is staged as `phalanx-kickoff.md` in the item's Git directory, and the prompt tells
   the session to read it.
3. With `claude_code_terminal` set, Phalanx opens the terminal. Otherwise the result's `argv`
   must be started unchanged in a new visible terminal at its `cwd`, by the Captain or the owner.
4. Rerun the command until it reports `confirmed`. A `pending` result means a start was already
   staged: verify that terminal before using `--restart`, and never start a second one.
5. Report inventory from `shift claude-sessions` on every wake. Entries with an `error` were
   launched elsewhere; inspect them, never adopt them. Treat a missing transcript as
   absence only for the configured Claude Code directory (`CLAUDE_CONFIG_DIR` or `~/.claude`)
   on this host.
