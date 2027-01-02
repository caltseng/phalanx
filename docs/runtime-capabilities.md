# Runtime capabilities

The Captain, keeper and worker prompts define the shared workflow. Use this table to map it
to native tools. If a capability is unavailable, use the stated fallback and report the gap.
Never substitute a hidden or headless process for a visible session, claim an unconfirmed
effect, or infer absence from incomplete inventory.

| Capability | GitHub Copilot app | Codex app | Claude Code ([pilot open](pilots/claude-code-audit.md)) |
| --- | --- | --- | --- |
| Shift config `runtime` | `copilot-app` | `codex` | `claude-code` |
| Optional shift config `account` ([scoped dispatch pauses](api.md#direct-writers-and-dispatch)) | Operator-chosen account label | Operator-chosen account label | Operator-chosen account label |
| Worker workspace (`session_workspace`) | Folder project ID that `add_repository` returns for the `worktrees` folder | Not needed; launch by worktree path | Not needed; launch by worktree path |
| Native ID for `--session-ref` / `--session-id` | Session ID, not a project or workspace ID | Thread ID | Transcript UUID: passed to `claude --session-id`, or `CLAUDE_CODE_SESSION_ID` in the desktop app; never the app's `local_` ID |
| Start a visible writer with the kickoff | `create_session` from the Captain chat with `project_id`, `name` and `launch_prompt` as the prompt | [`shift codex-thread`](codex-launch.md) starts and confirms a thread at the worktree without a project | [`shift claude-writer`](claude-code.md#launch-a-writer-in-a-terminal) starts or returns the command for a visible terminal, or returns the arguments for the [app's `start_session`](claude-code.md#launch-an-app-writer), or starts a [background session](claude-code.md#background-writers), and confirms against the transcript. The app [refuses unattended starts](claude-code.md#unattended-starts) |
| Inspect kickoff and inventory for launch recovery | Native session list and kickoff or metadata inspection | `codex-thread` reads first messages at the item worktree; for other inventory the owner supplies evidence | `shift claude-sessions` reads local transcripts, including session IDs, kickoff nonces and timestamps; absence is scoped to the configured Claude Code directory |
| Start a visible decision or helper session (not a writer) | `create_session` with a focused kickoff | Start a separate visible thread in the app, or use `thread/start` and `turn/start` on its durable [App Server](codex-launch.md#host-boundary) | Start a separate visible terminal with `claude --session-id <new UUID>` and a focused kickoff, or use the app's `start_session` on a turn the owner began |
| Cross-session messaging | `send_session_message` to the verified session ID for agent messages; use native original-message forwarding only when provenance is supported | On a supporting App Server, send to the verified idle thread with [`turn/start.toolOutput.kind: delegation`](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md#delivered-prompts-in-turn-summaries). This labels agent text; it does not authenticate the sender. If unsupported, report the gap rather than sending agent text as user input | `SendMessage` to a name from `ListAgents`, for terminal and app sessions on this computer. Delivery [may be held or unreported](claude-code.md#messages-and-permissions) |
| Autonomous mode for writers | Kickoff mode `autopilot` | `codex-thread` configures workspace-write, explicit writable roots, network access and `approvalPolicy: never`; denials fail rather than escalating | Owner-chosen `claude_code` argv or permission settings; otherwise approval prompts appear in the terminal. In the app, the owner's permission mode |
| Publish or [merge](sandboxed-publication.md#merge-from-a-sandboxed-writer) when the writer cannot read GitHub credentials | [`work publish`](sandboxed-publication.md) requests it from the host | Expected inside the workspace-write sandbox: [`work publish`](sandboxed-publication.md) | [`work publish`](sandboxed-publication.md) if the owner enables a sandbox |
| Recurring Captain wake on its own chat | Session automation (`save_session_automation`), every 5 minutes | Thread automation on the Captain's thread, every 5 minutes | In-session [scheduled task](claude-code.md#match-the-wake-timer) matched to `next_wake`, or a bounded wait in the same visible session; both stop when the session closes |
| Early wake when a writer goes idle | Idle notices can wake the Captain early; coalesce cleanup when nothing changed | No early wake documented; use the 5-minute wake | No early wake documented; use the scheduled wake |
| Scheduled keeper that starts a fresh run | App automation (`save_workflow`, `*/30 * * * *`) | Standalone or project automation every 30 minutes | An OS scheduler runs [`shift claude-captain --keeper`](claude-code.md#keep-it-running) every 10 minutes; it opens a visible terminal only for a session that provably stopped |
| Keeper starts a Captain with its own wake | `create_session` with a 5-minute `schedule` | [`shift codex-captain --keeper`](codex-launch.md#captain-threads); configure thread automation separately | [`shift claude-captain`](claude-code.md#start-a-captain) starts, finds or resumes it; the Captain schedules its own wake |
| Ending Captain starts its successor | `create_session` with `shift handoff`'s `session_name` and `kickoff` | [`shift codex-captain --handoff`](codex-launch.md#captain-threads) reconciles and starts the successor; configure its wake separately. The owner [sets any wider access](codex-launch.md#give-a-successor-its-predecessors-access) | [`shift claude-captain --handoff`](claude-code.md#start-the-successor-at-shift-end) starts it once; rerun on each wake |
| Rename a session | `rename_session` | `shift codex-rename` calls `thread/name/set` | No verified rename; retain the name in Phalanx records |
| Creator archive | `archive_session` by a verified creator or coordinator; Phalanx succession does not create that relationship. Skip if it would also remove the direct Git worktree. | **Refused:** the [Codex archive contract](codex-launch.md#archive-capability) cannot enforce creator-only cleanup | **Terminal and background:** each wake [closes completed writers](claude-code.md#close-finished-writers); there is no native archive. **App:** each wake lists completed writers and the Captain calls [`archive_session`](claude-code.md#archive) once for each; other sessions only without a Git worktree, after the checks and the owner's agreement |
| Predecessor archive delegation | No documented transfer of predecessor archive authority via handoff; keep the obligation with the verified creator or another natively authorized controller | No verified authority-preserving delegation | No verified native archival delegation |
| Launch prerequisites check | No verified check; report blockers with `--repository-blocked` | No Phalanx check | [`shift claude-readiness`](claude-code.md#check-readiness), also run on start, wake and launch |
| Repository trust gate | Owner trusts the folder project once for all item worktrees | No project trust root; any native trust decision belongs to the owner | Owner answers once per mapped checkout, which covers its item worktrees; see [folder trust](claude-code.md#folder-trust) |
| Open the operator dashboard | Browser canvas | In-app browser or preview if available; otherwise give the owner the link | **App:** open or focus it in the [browser pane](claude-code.md#open-the-dashboard). **Terminal:** give the owner the link |
| [Provider exhaustion](work-items.md#report-provider-exhaustion) | Copilot SDK `session.error` with a supported quota or rate-limit type | App-server error or failed turn with `usageLimitExceeded` | Stopped writer's local session JSONL with the supported assistant API error |
| [Writer usage](usage.md) | Writer submits the `copilot-usage-query` row; Captain finalizes from `usage_backfill` | Captain collects usage after the writer ends; no writer submission | Writer reads the confirmed session and subagent transcripts; Captain finalizes from `usage_backfill` |
| Cumulative compactions (`--compaction-count`) | No documented cumulative source; omit unless verified by runtime telemetry | Count the Captain thread's own persisted `compacted` records if its version records them and the rollout is verified complete; omit when the count cannot be verified | `compaction_count` for the Captain's exact session ID from `shift claude-sessions --cwd <Captain directory>` |

Use the [forwarding policy](../phalanx/prompts/forwarding.md) for owner messages. If the
runtime cannot preserve original-message provenance, report blocked forwarding; ordinary
agent messages do not carry owner authority. For refused archives, follow the
[cleanup policy](../phalanx/prompts/cleanup.md#creator-owned-cleanup).

## Pickup checkpoints

An early or scheduled wake is not a concurrent turn in a busy Captain session. Split delivery
and maintenance into bounded batches; use supported nonblocking tools for safe background work,
not for native launches. Use the [Captain checkpoint](../phalanx/prompts/captain.md#pickup-between-long-steps)
before the first batch, between batches (including after a merge or capacity release), and after
the final batch or an interruption. Do not add an idle polling loop.

At each checkpoint, the same owning Captain verifies current charter authority, reads fresh
unattributed status, and reconciles any uncertain launch receipts or unresolved intents by full
nonce before retrying those items. Apply *Fill capacity first*, including charter review flags,
and refresh after native confirmation or a capacity change. Apply the usual `workspace_blocker`
restrictions. Notifications are hints, not authority
to replay a batch. The next ordinary wake follows *Every wake* from fresh state; a checkpoint
does not replace a heartbeat when liveness needs one.

Skip checkpoints during an API outage, launch hold or exclusive deployment/client swap.
Resume at the first safe boundary after recovery and verification, respecting restored dispatch
settings. A checkpoint cannot preempt a blocking native call. Report a call that cannot yield and
resume pickup on return or at the next ordinary wake. Never interrupt an uncertain mutation,
delegate native launch or start a second Captain to catch up.
