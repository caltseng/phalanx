# Claude Code runtime

Claude Code runs Phalanx Captains and writers as visible terminal sessions that open by
worktree path, like the [Codex launcher](codex-launch.md). The shared stage and recovery
contract is unchanged. The adapter is covered by contract tests, but no live Claude Code pilot
has run yet; see the [Claude Code audit](pilots/claude-code-audit.md) for remaining gaps.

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

## Start a Captain

1. Start the Captain in a visible terminal with a fresh UUID, for example
   `claude --session-id <UUID>`, and ask it to print `phx shift prompt captain` and follow it.
   Its first wake registers it with `shift start --session-ref <that UUID>`.
2. Wake the Captain every 5 minutes from its own session: after each wake it waits within its
   shell timeout, for example `sleep 300` (PowerShell `Start-Sleep 300`), then runs the
   wake prompt. Read `compaction_count` for its own ID from
   `shift claude-sessions --cwd <Captain directory>` when it heartbeats.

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
