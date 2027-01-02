# Codex path-based thread launch

`phx shift codex-thread --captain ID --launch FILE` opens a Codex worker thread at an item's
prepared worktree without registering a Codex project. See the Codex column in
[runtime capabilities](runtime-capabilities.md). The launcher needs a shift config whose
`runtime` is `codex`. For `FILE`, see [Per-writer launch files](direct-sessions.md#per-writer-launch-files).

The command talks JSON-RPC to a local Codex app-server and:

1. refuses a launch whose worktree is missing or whose kickoff lacks the full writer nonce;
2. lists threads whose cwd is exactly the item worktree and reads the first turn of each. One
   carrying the nonce is reused; more than one is refused for the Captain to resolve; threads of
   other writers' nonces are ignored;
3. otherwise calls `thread/start` with `cwd` set to the worktree, `sandbox: workspace-write` and
   `approvalPolicy: never`, names it `session_name` and sends the kickoff unchanged with
   `turn/start`. Both requests set the same approval policy, explicit writable roots (the
   worktree, its Git directory and the common Git directory) and network access for Git and `gh`;
4. checks the first turn until the app-server has recorded that nonce-bearing first message, then
   confirms the writer with the thread ID, exactly like `shift writer --session-id`.

Rerun the same command after an interruption or lost reply: it recovers the thread by nonce and
replays the same confirmation. A thread interrupted before its first message is recorded is not
listed, carries no kickoff, and is never bound.

No Codex project is created or used, so the base checkout is never a workspace root.
Sandbox denials fail the command rather than prompting the owner for escalation. The writer
uses an in-scope alternative or reports an actionable blocker to the Captain. Native trust
decisions remain with the owner. Nonce recovery reuses an existing thread without changing
its settings. Existing project-based configurations and the owner-started thread flow are unchanged.

## Captain threads

After the keeper or ending Captain reconciles existing sessions, run one of:

```text
phx shift codex-captain --cwd ABSOLUTE_WORKSPACE --keeper [--parent CAPTAIN_ID]
phx shift codex-captain --cwd ABSOLUTE_WORKSPACE --handoff FILE
```

Use the same shift config and Captain workspace on recovery. `FILE` is the current saved `shift handoff`
result; the launcher uses its name and kickoff. Both forms use the worker launcher's
app-server path, but use `approvalPolicy: on-request`, restrict writes to the Captain workspace, and leave first-wake registration
to the new thread. The first message marks the config and predecessor (or `bootstrap`
for a keeper with no predecessor), so retries recover the same thread even after a rename.
A lock beside the shift config serializes overlapping launches until the kickoff is recorded.
Reconcile manually started threads without that marker before launching. The launcher does not
install a wake: configure the returned thread's five-minute automation separately.

### Give a successor its predecessor's access

A successor never inherits its predecessor's sandbox or approval settings. `codex-captain` always
starts it with the restricted settings above, and Phalanx never widens them. If the retiring Captain
has more access, such as full access without approval prompts, **the owner must set it** on the new
thread in the Codex app, or start the thread there with that access and the handoff's kickoff.
The successor needs:

- write access to the muster folder that holds `worktrees`, and to each mapped checkout's Git
  directory. Passing the muster folder as `--cwd` covers what is inside it;
- a connection to the [app-server](#durable-local-transport), whose default socket is under the
  Codex home and so outside the workspace;
- no step that waits for an approval. With `on-request`, an unanswered prompt stalls the turn and
  every later wake.

Each start, wake and launch checks the first two and reports them separately in
`runtime_readiness`: `Missing write access` comes from a real write to the muster folder, on
every OS, and the app-server reason from [readiness](#readiness-and-recovery). The
[handoff rule](direct-sessions.md#captain-succession) keeps the predecessor on shift until both
clear and the successor completes two wakes.

Use `shift codex-rename --session ID --name NAME` to retry a reported naming error or apply
an authorized rename.

## Archive capability

The installed `codex-cli 0.87.0` schema (`codex app-server generate-json-schema`) exposes
`thread/archive`, but `ThreadArchiveParams` takes only `threadId`: it cannot bind the caller
as the creating session or require the target to be stopped. Phalanx's `archive-check`
checks preservation and queue ownership, not native session authority. Do not use the raw
RPC to bypass creator-only cleanup. Record `refused` after the preservation check and notify
the owner once; record `archived` only after native proof of the owner's archive.

## Durable local transport

Install a complete Codex CLI package. Start the native daemon with `codex app-server daemon start`
where supported, or run `codex app-server --listen unix://` as a persistent process under the same user.
Both must offer the [documented WebSocket Unix socket](https://learn.chatgpt.com/docs/app-server).
The default path is `$CODEX_HOME/app-server-control/app-server-control.sock` (`~/.codex` if
`CODEX_HOME` is unset). For a custom socket, run `codex app-server --listen unix://ABSOLUTE_PATH`
and set `codex_app_server_socket` to the absolute filesystem path in the shift config. Keep the socket
in a user-private directory and use the app-server that owns the native sessions on that host.

Phalanx opens a fresh connection per invocation. Reconnect after an operator-managed restart using
the same socket, Codex home and account. Existing threads can be read or resumed from that home.
Keep the service running for in-flight turns to continue.

`codex_app_server` retains precedence and uses the exact configured argv with JSONL on stdin/stdout.
That command must connect to a persistent server and bridge its selected transport. A raw
`app-server proxy` does not convert JSONL into WebSocket frames. Explicit plain stdio
`codex app-server` is useful in an isolated fixture. It exits after the launcher finishes and interrupts
the first turn. `codex_app_server_socket` applies to launch, rename and readiness. Quota and usage
keep their separate read path, using explicit `codex_app_server` argv or plain stdio by default.

On supporting app-server versions, kickoff lookup uses `thread/turns/list` with a one-turn
limit. Older endpoints that do not recognize the method still use `thread/read`.

## Readiness and recovery

`phx shift codex-readiness` checks JSON-RPC initialization and `windowsSandbox/readiness` on the launch
connection. The Captain performs that bounded read on wake and before reserving new writers. Endpoint
reachability, quota, native workspace trust and Windows sandbox readiness are separate signals.
An older app-server that rejects the method as unknown can still dispatch. Its sandbox status is
`unsupported`, and a real native command in the item worktree is needed to verify execution.
`notConfigured` on a non-Windows app-server is expected. On Windows, `notConfigured` or `updateRequired`
requires the operator to restore the native sandbox through their supported Codex setup path.

A failed check appears on that Captain in Scribe and excludes the Captain from new reservations.
The next heartbeat rechecks and clears a resolved blocker. Other eligible Captains retain pickup.
An unavailable socket calls for checking the configured path, installed CLI and persistent server.
A handshake error calls for checking the configured JSONL or WebSocket transport.
Phalanx leaves Windows provisioning and security settings with the operator.

On Windows, a desktop app update can remove the installation a persistent app-server was started from.
The server still answers and reports `ready`, but native commands fail. For the Unix socket transport,
readiness finds the process that owns the connected socket and reports `stale_installation` when its
original executable is gone, or when its `code_mode_host` feature is enabled and
`codex-code-mode-host.exe` is absent from that installation. A process it cannot inspect, a relay, an
explicit `codex_app_server` command, a remote command host or an older server without that feature
list is not blocked by this check.

Keep the launch file locally. A normal rerun checks only the bound thread if the writer is confirmed.
When a confirmed writer reports native execution failure, verify the affected turn in the visible thread
and rerun the original `codex-thread` command with `--resume-after TURN_ID`. This records the failure
in the item timeline even if readiness is still blocked. Retry the same command after readiness returns.
It verifies the current binding and local nonce, resumes the same thread and sends one continuation
after the named finished turn. If a newer turn is present, reconcile it in the native app. On older
app-servers without paginated turns, continue the verified bound thread in the native app and record
the recovery with `shift action`. Keep the writer, credential and worktree throughout.

### Recover a stale Windows app-server

The operator, or a Captain with authority over that service, replaces only the affected process:

1. Identify it. Its command line has `app-server --listen` with this shift config's socket, and its
   executable path isn't the one found in step 2. Record the full arguments, including every `-c` sandbox
   setting, and its `CODEX_HOME`:

   ```powershell
   Get-CimInstance Win32_Process -Filter "Name like 'codex%'" | Format-List ProcessId, ExecutablePath, CommandLine
   ```

2. Find the current executable and confirm that the command host is beside it. Finish a pending app
   update through the app first if either file is missing.

   ```powershell
   $resources = Join-Path (Get-AppxPackage OpenAI.Codex).InstallLocation 'app\resources'
   Get-Item "$resources\codex.exe", "$resources\codex-code-mode-host.exe"
   ```

3. Let any turn that is still making progress finish. Stop that one process ID, leaving the desktop
   app and its own app-server running.
4. Start `$resources\codex.exe` as the same user, the way the service normally starts, with the recorded
   arguments and `CODEX_HOME`. The same socket, account, sandbox setting and native sessions carry over.
   Update any startup entry that names a versioned package path.
5. Run `phx shift codex-readiness`. Continue when `app_server` is `reachable` and `blocker` is null.
   The next heartbeat then restores pickup.
6. Verify execution. For each confirmed writer whose turn failed, rerun its original `codex-thread`
   command with `--resume-after TURN_ID` as above, and watch the same thread complete `work status`.
   With no affected writer, use the [isolated launch](#owner-verification-before-codex-intake).

Don't replace the writers, copy files into the removed package or change sandbox and trust settings.

## Owner verification before Codex intake

After adopting the server and client builds, verify one authorized launch on a healthy runner.

1. Run `codex-readiness`, then `shift wake` and `shift launch` for an isolated item. Confirm the
   target Captain is eligible and the app-server reports `ready` on Windows.
2. Run `codex-thread` for the prepared item. Open the returned thread in the Codex app, verify
   the kickoff nonce and item worktree, and observe the writer run `work status` after the launcher exits.
3. Rerun `codex-thread` and confirm `"reused": true`, the same confirmed writer and thread IDs and
   continued work through a client reconnect. If verifying restart, use this isolated run and resume
   an interrupted turn in place.

Record the runtime version, transport, sandbox status and redacted launch evidence separately from
merge verification. A Windows runner whose native sandbox reports `updateRequired` still needs a
healthy live verification after the operator restores readiness.
