# Direct sessions: coordination, not a gate

Native Captains, registered writers and an independent GitHub reconciler are the only
execution path. Phalanx records, reconciles and flags; it adds no permission gate beyond
repository checks/reviews/rulesets, trust and credentials. See the [implementation map](architecture.md)
for code ownership and [operating guide](direct-path.md) for commands.

## Sources of truth

| Owner | Authoritative for |
| --- | --- |
| GitHub | PR identity/state/head/base, checks, reviews, merges, deployments and branch contents |
| Phalanx API | Items, dependencies, executions, attempts, writer bindings/nonces, Captain registrations, questions/replies, evidence, reports, flags and timestamped observations |
| Execution host | Native sessions, configuration, credentials, worktrees, artifacts and logs |

Only the server writes queue storage. Clients use authenticated API requests, not local
SQLite queues/publication journals. GitHub wins over cached PR facts. Chat/handoff notes
are hints to verify against current API, GitHub and native state, never another queue.

## Read-only placement and dispatch

Read-only placement is a declared restriction, not a filesystem permission check.
Keep verified checkouts, native trust and Scout credentials; Scout does not need
a native writer workspace. Read-only status stays with the registration.

Dispatch requires a separate Captain registration with its own wake schedule,
charter, runner credentials and native permissions to write the managed worktree
root and Git metadata and to create and inspect writer sessions. A wake hint to a
verified eligible peer grants no authority. Without a writable peer, work stays
queued. Cleanup remains with the native creator or documented retirement handling;
leave the session and worktree intact if preservation cannot be checked.

After updating the API, client and prompts, verify a scheduled read-only wake
advances due Scout work and reports `workspace_blocker` without writing launch
observations or refreshing prepared checks. Confirm a queued item names only
writable Captains for pickup and a writable peer can reserve and confirm it normally.

If a Captain becomes read-only after losing a registration reply, re-run the
per-item `shift launch` with the original arguments to match the staged intent
against the server's full nonce. A `receipt_only` result is evidence of the
existing binding, not a launch instruction; reconcile native inventory before
any disposition. Do not retry under a different Captain identity.

## Writer registration and fencing

1. The Captain prepares an isolated item worktree, creates a token/full launch nonce, saves
   the credential in its Git directory and registers an intent through the API. Expected
   versions, one open writer per execution, dispatch pause and persisted Building/Total
   limits are checked atomically. Intents/waits consume Total; replacement adds no extra slot.
   A per-worktree file lock serializes staging, registration and credential promotion, so a
   concurrent Captain's refused launch cannot overwrite the accepted writer's credential.
2. `shift launch` returns a task-first name (at most 40 characters, suffix `[phx]`), item/writer
   IDs, full nonce, kickoff and a short `launch_prompt`. Launch stages the exact kickoff in the
   worktree's Git directory; the prompt carries the full nonce and `kickoff_sha256`, and
   `work kickoff --sha256` prints the kickoff only when its digest and the worktree's writer nonce
   match. Names redact recognized credentials/URLs and normalize
   whitespace; identical goals may share names. Identity is the registered session ID/full
   nonce, never title text. The kickoff distinguishes the Phalanx control command from the
   repository's prepared checks prefix. When the checks environment is missing or stale,
   the writer keeps working, relies on repository CI and tells the Captain, which refreshes
   it; writers never borrow environments or install packages.
3. Launch and confirm one native session per reservation. A reservation's `running` state
   does not prove a native session ran. Follow **Launch identity/recovery** in the
   [Captain workflow](../phalanx/prompts/captain.md#every-wake) to reconcile an uncertain
   reservation by full nonce before retrying that item. Other eligible items can proceed
   within current capacity.
4. Replacement names the current writer and attests its exact session stopped after local
   work is preserved. The server ends the old attempt and revokes its token atomically.
   Only the owning Captain handles an unconfirmed intent until it ends, goes stale or
   abandons it. Silence/progress age alone never proves a writer stopped.

Tokens have no timed expiry; ended/replaced writers cannot submit. `work next` resumes
eligible work. The canonical worker [work loop](../phalanx/prompts/worker.md#work-loop)
and [outage protocol](../phalanx/prompts/worker.md#control-plane-outages) govern continuation.

### Per-writer launch files

For launchers that take `--launch <file>`, save one complete, unchanged reservation object
per JSON file, in a private directory outside the checkout. With `shift launch --item`,
save the returned object as-is. With `shift launch --fill`, save each successful element
of `launches` to its own file, including when `outcome` is `partial`. Keep all fields and
values, including `writer`, `session_identity` and `kickoff`. Do not save the batch envelope
or entries from `errors` as launch files.

For example, if a batch returns `launches` for A and B and an `errors` entry for C, save A
and B separately and pass only the corresponding file to each writer's launcher. C gets
no launch file. If C may have been reserved, reconcile it using the full nonce from the
recorded intent and native inventory under **Launch identity/recovery** in the
[Captain workflow](../phalanx/prompts/captain.md#every-wake). Never blindly reserve C again.

## Evidence submission

The scoped credential is at `git rev-parse --git-path phalanx-writer.json`, never chat text
or a committed file. Writers run `work status|next|progress|result|question` from the item
worktree. Results bind the live writer, attempt, stage and expected version in the write
transaction; retries are idempotent. Progress updates the visible note/timestamp.
Questions preserve prompt/options/default/handoff; Captain replies record
`answered_by: captain`, while owner is the default. See [Owner decisions](../phalanx/prompts/captain.md#owner-decisions)
for child-session routing, including decisions without a work item.

`status` and `next` return `last_reply` (or null) with the latest exact answer, version,
timestamp and attribution. Opening another attempt does not change that reply version.
Reports use drafting/review/storage of the exact content-addressed draft; the server retries
final storage without redrafting. [STATE_MACHINE.md](../STATE_MACHINE.md) is authoritative
for transitions and final-output guards.

### PR publication and delivery

Stages are `development -> self_review -> publication -> delivery`. The writer commits and
reviews the exact candidate, pushes the prepared item branch
and opens/reuses one PR at the explicit target base. Publication supplies its primary URL;
a PR merged by an earlier execution cannot be reused. Each created description ends with the
[model line and footer](../SPEC.md#dispatch-flow).

Apply the worker's [merge decision](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery)
and [stage instructions](../phalanx/prompts/worker.md#stage-results) for current target/mode.
These are writer policy, not new reconciler predicates.

Owner/Captain target steering is audited and cannot switch PR/report. Draft delivery records
`draft_published`, ends the writer and satisfies no ready/check-in dependency. A verified
merge remains authoritative for either PR target, including draft-mode work. Ready-only
completion may later be enriched by an owner merge without restarting its writer.
An open ready PR under draft mode raises `draft_required`; changed heads queue self-review.

## GitHub reconciliation

The reconciler reads git/GitHub and posts timestamped idempotent observations, without
launching/stopping native sessions, making GitHub writes or opening queue storage.
Incomplete reads post no false snapshot and back off independently by repository.

New PR items use `phalanx/<goal-slug>-<12-hex-digest>`. The server freezes
the sanitized slug (at most 40 characters) in the item ID at intake, so goal edits
and retries do not rename the branch. Legacy PR items keep `phalanx/<full-sha256>`.
Worktree locations still use the full item digest, independent of the branch name.
Upgrade runners and reconcilers to versions that support both formats before switching
the server to a version that always generates readable branches.

Before publication, discovery and branch-only observations require the deterministic item
branch. After publication, the registered repository and execution's primary URL identify
the PR. A non-default head additionally must match the current publication handoff SHA,
or the candidate when no handoff exists. A completed ready PR retains the existing proven
descendant-merge path. No prefix alone grants an exception; target and merge predicates
still apply. See the worker's [branch contract](../phalanx/prompts/worker.md#work-loop)
for prepared branches and repository instructions.

| Observed fact | Server behavior |
| --- | --- |
| Primary PR merged into target by anyone using merge/squash/rebase | Verify delivery; record final head, merge commit, time and method. |
| Closed without merge | The Captain replies so the writer reopens the same PR, restoring its branch if needed. A deliberate close needs an owner decision. Never open a replacement silently. |
| Merged into the wrong base | Keep the item waiting for an owner decision. |
| Ready primary head on target with required checks green, no feedback/conflict | Complete ready-only work, or retain checked-in work awaiting merge. |
| Head drift, conflicts, failed checks or actionable feedback | Raise evidence/flags for the retained writer. A moved target tip alone is not a conflict. |
| Item branch reachable from base without a PR | Flag only. |

Older snapshots do not replace newer ones except an observed merge; unchanged observations
do not bump versions. Missing trusted readiness policy remains a visible wait, but cannot
invalidate a verified merge. Failures for one execution are reported with its ID while
the pass continues for others. See [reconciler operation](direct-path.md#run-the-github-reconciler).

Completed ready PRs are paged independent of deployment opt-in/window. Reconciliation skips
GitHub lookups when the latest recorded observation shows the primary PR closed without merging.
Their verified `{head, base}` comes from `output_revision`, not the compact `{kind, url}`
output reference. A different merged head needs GitHub ancestry proof matching the verified
head. Unrelated heads, wrong-base and closed-unmerged PRs do not enrich completion.
One audited transition updates the output and releases check-in dependents atomically;
repeated observations do not bump versions. This grants no authority to merge ready-only work.

Optional `post_merge_check` is the exact name of one check run that the target branch's push
produces: its required CI check (`Tests` for Phalanx) or a post-merge deployment job. A
deployment job that waits for CI never starts when CI fails, so name the CI check to catch
those failures. It observes the exact delivered **merge commit** for up to 24 hours,
stopping on success. The result shows on the closed item; success and a check still running
raise no flag. A failure stays flagged,
past the window and through pending reruns, until that commit passes or a later commit on the
mapped base branch that contains it does. Each pass searches the branch's 20 newest first-parent
commits; recovery is recorded as `deployed` with the passing commit in `deployment.recovered_by`.
To bound GitHub requests, each pass rechecks at most five recorded failures per repository,
least recently checked first.
Only failed and missing checks become Captain actions. After the window,
failure stays and a check still pending raises `deployment_missing`.
Changing/removing configuration retires old signals without provider reads. These observations
match delivered PR/head/merge commit and never change state, output or version. Closed
executions never raise `observation_stale`. Check-in completes on merge without a deployment stage.

## Deviation flags

Flags carry identity, reason, first-seen time and recovery, clearing when their condition
clears. Every flag names something someone must do: successful, still-running and
self-resolving conditions show on the item instead. Flags are work for Captains and writers;
they reach the owner only as `no_live_captain`, as steps to reopen a stopped Captain session,
as `host_merge_authorization`, which only the owner can grant, as `successor_blocked`, as
`writer_startup_prompt`, or when a Captain
[escalates](#escalate-to-the-owner).

`merge_outside_check_in_target`, `merge_after_execution_stopped`,
`independent_review_gate_violation` and `independent_review_order_uncertain` describe a merge
that already happened, so they stay open until a Captain or the owner
[records the review outcome](work-items.md#review-a-flagged-merge).

| Flag | Condition / recovery |
| --- | --- |
| `captain_stale`, `no_live_captain` | Captain liveness/recovery follows the [continuity rules](direct-path.md#captain-shifts-and-handoff); [retire](#retiring-stale-captain-registrations) verified-lost stale Captains. |
| `successor_blocked` | 30 minutes after a handoff began, no successor has [proved itself](#captain-succession). The retiring Captain stays on shift; the owner fixes the named access or prompt, or starts a successor that has it. |
| `captain_idle_with_work` | Runnable unassigned work for 60 minutes with admission available, dispatch on and no deliberate hold; launch or refresh a justified hold. Before then, `shift wake` lists `launch_stalls`: items eligible for free capacity at both the Captain's previous and current wakes and still unlaunched, aged from readiness or the end of a withdrawn reservation. A pause, hold, dependency, full capacity or other exclusion at either wake restarts the two-wake count; the worktree root's `.phalanx-launch-observation.json` records each Captain's last observation. |
| `pickup_blocked` | Unassigned work waiting 30 minutes on scope/authority or checkout/trust; a Captain follows the shared pickup reason/recovery; it is not a Captain-failure signal. |
| `launch_unconfirmed` | Unconfirmed for ten minutes; recover the same reservation by full nonce as above. |
| `writer_startup_prompt` | A terminal writer opened but is probably waiting at a [startup question](claude-code.md#startup-questions). The owner answers it in the named window; the flag ends when the writer is confirmed or ended. |
| `host_merge_unconfigured` | An [allowed host merge](sandboxed-publication.md#merge-from-a-sandboxed-writer) has no responsible live Captain with the repository configured in a writable workspace; configure it there, or the owner hands the item to a Captain that has it. |
| `duplicate_writer` | Two sessions carry one item's ID/nonce; stop the unregistered one. |
| `orphan_session` | Unregistered session or blocked/refused archival, except a predecessor verifiably retained for a live writer; the creator preserves work and records the outcome. A session left open blocks no work, so it stays in the API and Captain output and never reaches the dashboard's Needs you. A reported runtime-verified alias that uniquely matches a registration in the same provider scope counts as registered. |
| `no_progress`, `worker_overdue` | No progress/stage advance for two hours while busy, or writer overdue after three hours; inspect before nudging/replacing. |
| `writer_stopped` | Native stopped/error without result; resume the same session or safely replace. |
| `deployment_failed`, `deployment_missing` | The [post-merge check](#github-reconciliation) failed, or is still pending 24 hours after check-in; rerun or repair it. |
| `active_overdue` | Open for 90 minutes from the first attempt without a [recorded hold](writer-operations.md#holds-and-overdue-work); inspect delivery evidence and unblock it. |
| `head_drift` | The PR head differs from the publication handoff or held candidate; publish, review the new head or re-record the hold. Other drift is recorded with the writer's next result. |
| `checks_failed`, `review_feedback`, `pr_closed` | Writer addresses fresh GitHub evidence. |
| `reconciler_stale`, `observation_stale` | Reconciler heartbeat/open-item observation older than 15 minutes; inspect pass errors and restore the exact owned service or escalate. |

### Escalate to the owner

Escalate only a problem that no Captain, writer, retry or rerun can settle, after recovery is
exhausted. State the problem and exactly what the owner does; it then appears in the
dashboard's **Needs you** and goes to `notify_command` once per escalating Captain.

```text
phx shift escalate --captain <id> --item <item> --execution <execution> --reason "<problem and why recovery failed>" --action "<what the owner does>"
phx shift escalate --captain <id> --item <item> --execution <execution> --clear
```

`--captain` must name a live Captain. `captain_id` in `/v1/flags` records who last escalated
the problem. The escalation outlives that Captain's shift; each wake lists it until any live
Captain confirms the owner acted and clears it. Ask questions through the writer instead.

## Captain succession

`shift handoff` saves the handoff and checks the successor; the retiring Captain reruns it each wake.

- **Proof.** The retiring Captain stays `active`, and keeps covering work, until its successor is
  live, reports no launch blocker, including missing write access to the muster folder, and has
  recorded two wakes. The second wake shows that the first one's turn finished. The next
  `shift handoff` then marks the retiring Captain `ending`.
- **No overlap.** Until then the successor is on trial: its `shift wake` returns only
  `handoff_trial`, and the server gives it no pickup, launches, item handoffs or owner routing.
- **Lost predecessor.** If the retiring Captain goes stale, the trial ends and the successor takes over.
- **No proof.** 30 minutes after the handoff began, `successor_blocked` names the reasons in Needs you
  and goes to `notify_command` once. The retiring Captain stays on and starts no other successor. The
  flag clears when the successor proves itself. If the owner starts another one with the same `--parent` instead, the live one counts.
- **Owner stop.** A note that starts `Stop condition met:` ends the shift at once, without a successor.

How a successor gets the access it needs depends on the runtime; see
[Codex](codex-launch.md#give-a-successor-its-predecessors-access) and
[Claude Code](claude-code.md#start-the-successor-at-shift-end).

## Retiring stale Captain registrations

`POST /v1/captains/{captain_id}/retire` ends a non-live registration that can no longer
heartbeat, clearing its `captain_stale` flag. Use `phx shift retire-captain --captain <live
id> --stale <id> ...`. A live, non-ended Captain passes its own `captain_id` and the open
writers and intents of the retired registration transfer to it. The owner may omit
`captain_id`: unconfirmed intents are then abandoned and confirmed writers remain claimable
by any live Captain. A live registration, an ended one, or the target as its own actor
returns 409.

Evidence follows the [removal rules](api.md#removing-obsolete-captain-registrations): exact
`session_ref`, `runtime`, `session_id`,
unchanged `expected_heartbeat_at`, `observed_at` within the linked freshness window and `evidence`.
`outcome` is `archived`, `deleted`, `not_found` or `inactive`. `inactive` means the exact
native session exists but its latest native activity, `native_last_activity_at`, is no later
than the registration's last heartbeat, so it stopped coordinating. Never retire on
staleness, an API outage or an unknown lookup. Retirement doesn't move the heartbeat, so a
retired registration can still be removed later once it owns no open writers. Repeating the
request returns the original immutable receipt.

## Hand work to another Captain

The owner can move one item, several items or a whole shift to any live Captain, on any
runtime, while the current Captain is still working. No charter edit or new item is needed.

1. Keep the Captain that should take over open. Scribe's Captains section lists the live ones.
2. In Scribe, signed in as the owner, choose **Hand off…** on the current Captain or **Hand off
   this item…** in an item's details. Or run one of these yourself in a terminal with the
   owner token and type `yes`:

   ```text
   phx handoff <item> [<item>...] --to <captain> --reason "<why>"
   phx handoff --from <captain> --to <captain>
   ```

3. Read the result. It lists anything the new Captain still cannot do for each item.

The new Captain picks the work up on its next wake.

**What moves.** Coordination only. An open writer keeps its session, credential, attempt,
branch, worktree, uncommitted drafts, PR, review history and pending question. The new
Captain becomes its owner and keeps or replaces it. CI, independent review, merge authority,
repository trust and sandbox limits don't change. `--from` also ends the source registration;
its next heartbeat is refused with the reason, and it must not register again.

**One writer.** While the new Captain is live and active, every other Captain is refused when
it registers, replaces, withdraws or holds that work, and queued items are offered only to
the new Captain. If it ends, hands over to its own successor or goes stale, normal [recovery](recovery.md) applies. A writer that
was handed over can be ended or replaced only after `phx shift writer ... --state stopped`
records its stop. The Captain that launched it can still report that state, even after its shift ends,
because a Captain on another runtime may be unable to see or stop the session. If nobody can
confirm the stop, keep the writer. If the work returns to the Captain that launched the writer,
that Captain replaces it as usual. Retiring a stale Captain keeps the record of which Captain
launched its writers, so a later handoff still names that Captain and its machine.

**Proof.** `POST /v1/handoffs` accepts only the owner token or an owner Google session, and
refuses requests that carry a Captain's identity. The new Captain reads `handoff` from `phx shift
status` or the item itself, so it never relies on a relayed message. `phx handoff` needs an
interactive terminal, and a local board without sign-in has no handoff control. The server
cannot tell the owner from an agent that was given the owner token and calls the API directly.
Keep that token out of agent sessions, or use [Google sign-in](google-sign-in.md), when you
need that distinction; `authenticated_by` shows which was used.

The body takes `destination_captain_id`, an optional `reason`, and either `item_ids` (up to 100)
or `source_captain_id`. Each request needs an `Idempotency-Key`. Scribe's retry reuses it, and the CLI prints one to
pass with `--key`. Repeating a request returns its original receipt without undoing a later
handoff; reusing the key for a different request is refused. Either every named item moves or none does.

Across machines, the worktree and unpushed commits stay on the original host. Publish or
copy them before replacing the writer there.

### Handed-over work

For Captains:

- `owner_handoffs` in `phx shift status` lists work the owner gave you. Confirm it from the
  item's server `handoff`; a relayed message is not proof. Never request a handoff yourself.
- Keep the item's writer. To replace it, verify that its session stopped, record
  `phx shift writer ... --state stopped`, then launch with `--replaces`.
- When your own work is handed away, stop acting on it. If the new Captain cannot see a writer
  session that you can, report its state after checking it.
- When your heartbeat says the owner handed off your shift, stop without registering again or
  starting a successor.

## Failure and recovery

Server restarts preserve bindings/token digests; writers retry identical requests.
Stopped-writer replacement preserves local work and reconciles external effects.
Stale native/provider observations never authorize discarding work. See [Recovery](recovery.md).
Only API/server-host administration opens queue storage; upgrades leave unused runtime
files untouched and never delete live records.

## Decisions

The historical D1-D8 record and subsequent amendments live in the [decision log](decisions.md).
Current writer behavior is specified above and in [writer operations](writer-operations.md);
current Captain behavior is in the [operating guide](direct-path.md#captain-shifts-and-handoff).
Existing-store changes follow the [reviewed adoption procedure](deployment.md#existing-installations),
not a retired-path migration checklist.
