# Codex path-based thread launch

`phx shift codex-thread --captain ID --launch FILE` opens a Codex worker thread at an item's
prepared worktree without registering a Codex project. It is the Codex row of the
[runtime capabilities](direct-path.md#runtime-capabilities) for starting, inspecting and
recovering worker sessions, and needs a shift config whose `runtime` is `codex`. `FILE` is the
saved `shift launch` JSON, kept outside the worktree.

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

Use `shift codex-rename --session ID --name NAME` to retry a reported naming error or apply
an authorized rename.

## Archive capability

The installed `codex-cli 0.87.0` schema (`codex app-server generate-json-schema`) exposes
`thread/archive`, but `ThreadArchiveParams` takes only `threadId`: it cannot bind the caller
as the creating session or require the target to be stopped. Phalanx's `archive-check`
checks preservation and queue ownership, not native session authority. Do not use the raw
RPC to bypass creator-only cleanup. Record `refused` after the preservation check and notify
the owner once; record `archived` only after native proof of the owner's archive.

## Host boundary

The thread must keep running after the launcher exits, so the default client
`codex app-server proxy` connects to Codex's durable local app-server daemon. Install the
packaged Codex CLI, start the daemon with `codex app-server daemon start`, and confirm that
`codex app-server daemon version` reports it running. To use another endpoint, set
`codex_app_server` in the shift config to the client argv. This setting also applies to
Codex quota and usage collection, which default to plain `codex app-server` when it is
unset. For example, to use a specific daemon socket, set it to
`["C:\\path\\to\\codex.exe", "app-server", "proxy", "--sock", "<socket>"]`.

On supporting app-server versions, kickoff lookup uses `thread/turns/list` with a one-turn
limit. Older endpoints that do not recognize the method still use `thread/read`.

A plain `codex app-server` (stdio) server stops when the launcher exits: the thread and its
kickoff persist, but its first turn is interrupted. Use it only for verification, or have the
owner continue that thread in the Codex app.

## Owner verification before Codex intake

Before enabling Codex intake, the owner verifies one completed launch:

1. Run `codex-thread` for a prepared item.
2. Open the returned thread in the Codex app and confirm that it runs at the item worktree (not
   a project or the base checkout) and shows the kickoff with its nonce.
3. Confirm `work status` shows the writer confirmed with that thread ID, and that a rerun
   reports `"reused": true` with the same ID.
