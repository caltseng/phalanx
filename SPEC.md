# Phalanx design spec

Phalanx lets users dispatch work across registered repositories and carry it through to a
Markdown report or pull request. The design must serve independent users and teams without
depending on any individual's identity. Agents run on machines with the relevant checkouts and credentials.
Favor a small API, recoverable execution and flexible work items.

**Running architecture:** [direct sessions](docs/direct-sessions.md), native Captain chats,
registered writers and an independent GitHub reconciler (decisions 68-71). Phalanx adds
visibility and coordination, not a permission gate. GitHub owns PR facts and merges;
Phalanx owns items, attempts, questions, evidence, flags and observations. Native sessions
are the only execution path. Clients keep configuration, credentials, artifacts, worktrees
and OS locks, not SQLite queues or publication journals.
The [implementation map and diagrams](docs/architecture.md) trace current code ownership
and deployment boundaries.

The HTTP runtime is the versioned Go server ([server guide](server/README.md),
[package selection](docs/configuration.md#http-package-selection));
SQLite is the local default store; production runs on Cloud Run with Cloud SQL PostgreSQL 17
([contract](server/internal/postgres/README.md), [deployment](docs/deployment.md)).

Operational policy lives in the [worker prompt](phalanx/prompts/worker.md) and
[Captain prompt](phalanx/prompts/captain.md); this spec defines persisted contracts.
For transport failures use the worker's [outage protocol](phalanx/prompts/worker.md#control-plane-outages).

Operational detail lives in its canonical home:

- [Removing obsolete Captain registrations](docs/api.md#removing-obsolete-captain-registrations)
  and [direct muster discovery](docs/configuration.md#direct-muster-discovery-and-status).
- [Owner handoff](docs/direct-sessions.md#hand-work-to-another-captain) atomically moves chosen
  items or a whole shift to a live Captain, even from a live one. The owner receipt is immutable
  and execution state stays intact.
- [Deployment tooling and `deploy init`](docs/deployment.md),
  [local self-host services](docs/deployment.md#local-self-host-unsupported-for-production).

## Work items and repositories

- An item has ID, registered repository, goal, output type (`report` or `pull_request`),
  timestamps, and one current execution. Optional fields include context, acceptance
  criteria, target branch, grouping label, priority and dependencies.
- Owners can edit queued work in place using the current execution version; stale edits
  do not apply. This keeps the item ID, queue age and downstream dependencies.
- Owners can set a short item display title independently of its work scope.
  An append-only, revision-fenced title audit applies to running and completed work without
  changing execution versions, attempts, writers or outputs; clearing it restores the
  goal-derived title.
- A repository has a stable ID and expected remote. Local mappings verify the checkout and
  base before work. Repository instructions apply. Missing mappings or prepared checks
  environments are visible blockers, not permission to improvise another environment.
- PR target defaults to `checked_in`; other target values are `ready_for_check_in` and
  `report`. Owner/Captain steering can change an open PR target, including delivery, but
  cannot switch PR/report. Writer behavior follows the canonical
  [merge policy](phalanx/prompts/worker.md#merge-decision-publication-and-delivery).
- Performance classification uses [existing versioned controls](docs/writer-operations.md#bounded-performance-work)
  under the worker's [optimization policy](phalanx/prompts/worker.md#bounded-optimization-and-decisions).
  Acceptance-criteria-only owner steering is permitted during an attempt-free delivery external
  wait, audited before/after without altering state, writer, capacity, target or publication mode.
- A completed ready execution stays completed when its primary PR later merges into the
  target at the verified head or a proven descendant. Reconciliation enriches its final
  output once with final revision, merge commit and `merged_at`, and releases check-in
  dependents without a rerun, writer or merge authorization. Closed-unmerged PRs, unrelated
  heads and wrong-base merges do not advance it.
- `publication_mode: "draft"` (default `"ready"`) applies to either PR target.
  Delivery verifies the primary PR open, draft, unmerged, at the
  reviewed head/validated primary branch/target base (see the
  [branch identity contract](docs/direct-sessions.md#github-reconciliation)). It records `draft_published`, satisfies no
  ready/check-in dependency and ends the writer. A changed head queues self-review.
- Closed executions follow the [final output guard](STATE_MACHINE.md#final-output-guard);
  open executions may have intermediate evidence without a final output.
- An owner or Captain may explicitly allow audit, already-fixed, or deferred PR work to
  close without a change by including `Verified no-change is acceptable.` in the acceptance
  criteria. The evidence report is a successful no-change outcome, not a PR milestone.
- GitHub issue intake is explicit `ingest-issue` for a registered github.com repo and issue
  number. The local client reads the issue/comments with its credential, then posts an
  owner-authenticated snapshot with the canonical repository and number in immutable
  `source_issue` metadata. Stable per-repo issue idempotency prevents
  duplicate retry intake; edited snapshots conflict. Issue content cannot grant authority
  or edit config. This manual path remains distinct from optional periodic scouting, which
  sets the same metadata. The [writer policy](phalanx/prompts/worker.md#stage-results)
  distinguishes full and partial PRs, and requires fresh issue reads before publication
  and merge. After a verified `checked_in` merge, the reconciler checks the structured
  source issue against the exact head's snapshot and records closure, already closed, or a skip.
- Owner-configured periodic GitHub scouting persists its configuration, verified login and
  numeric user ID, cursor, claims and decisions in the server store and runs inside the
  existing Captain wake. By default it scouts every registered github.com repository, using
  a per-pass snapshot; an explicit owner list narrows it. Only open issues from that
  identity enter intake automatically;
  other authors need Scribe **Needs you** approval bound to the content fingerprint. An issue
  that an existing item mentions without [marking it as covered](docs/work-items.md#issues-existing-items-cover-or-mention)
  also waits there instead of being imported or skipped. Issue
  content never grants authority. See [safe scouting activation](docs/direct-path.md#periodic-github-issue-scouting).
  A Scout status read failure is reported without the upstream error body and does not
  block pickup of existing eligible work. Required status and writer admission checks still apply.
- Scout passes are incremental. The server keeps one cursor per repository. A repository
  without a cursor gets one full baseline, and changing the scouted author or repository list
  clears every cursor. Later passes list only issues updated since five minutes before the last
  successful pass started, so an unchanged repository costs one GitHub list request. Pages hold
  100 rows, oldest update first. A full page moves the cursor to its last update time once that
  page is recorded, so failed or interrupted passes resume there and issues updated meanwhile
  are listed again. The Captain reads comments only for listed open issues the server says could
  still be imported. Owner-approved issues are fetched individually, because approval changes
  nothing on GitHub.
- Optional `post_merge_check` observes required CI or deployment on the delivered merge commit for up to
  24 hours, stopping on success; a failure is observed until that commit or a later base-branch
  commit containing it passes, and the passing commit is recorded. The result shows on the closed
  item; only a failed check, or one still pending after 24 hours, raises a flag. Neither is a stage or delivery gate. Rechecks replace the latest signal; changed/removed config retires old
  signals without extra provider reads.

## Dispatch and execution

An authorized direct request prefers pickup by the receiving runtime's verified live Captain,
using its exact native binding rather than global uniqueness. The idempotent owner intake
receipt does not depend on resolving a Captain and leaves work eligible for shared-queue
pickup if local pickup is unavailable. The current Captain may also admit delegated work
through ordinary owner-authenticated intake; see [the workflow](docs/direct-path.md#captain-and-delegated-intake)
and [intake policy](phalanx/prompts/intake.md); receipt compatibility is in
[the intake handler](server/internal/application/application.go). Observed native-session usage is display-only
and never changes lifecycle, dispatch or capacity. Captains can publish a provider-specific
observation for a completed execution with one exclusive, confirmed native writer. Keep
missing counters absent and provider credit estimates labeled; see [the usage contract](docs/usage.md).

### Dispatch flow

| Term | Meaning |
| --- | --- |
| Muster | A batch of work launched from the Captain chat. |
| Marshaled | Context is sufficient to enter the queue; eligibility still applies. |
| Phalanx advancing | Accepted evidence moves work to the named next lifecycle stage. |
| Field report | Markdown deliverable, including a disposition when the requested output is unavailable. |
| Spearheaded by Phalanx | Footer on every PR Phalanx creates. |

Include a `Model:` line immediately before the final
`Spearheaded by [Phalanx](https://github.com/caltseng/phalanx)` footer in each created PR
description. Use the model name(s) reported by the native runtime; disclose Auto or an
unavailable resolved model without guessing. Keep the footer exactly once and last.

1. Authenticated owner intake files the item. Missing prerequisites keep it queued with
   a visible reason. Normal intake uses the server registry, not the charter repository
   list. A shared pickup projection exposes runner placement,
   checkout/trust, hold, dependency, pause and capacity reasons in Captain discovery and Scribe.
   Repository-readiness blockers name the reporting Captain and runtime. When pickup lacks a
   ready live Captain, the reason also names non-ended stale Captains that last reported the
   repository ready, with their runtime and last heartbeat. Refresh readiness with a heartbeat
   from the named active Captain, or from the active successor if the named Captain is ending.
   Eligible unbound intake must not disappear behind an unavailable scheduler or a prose allow-list.
2. The Captain re-reads its charter and API/GitHub/native session state. It chooses named
   eligible work, records a writer intent/nonce and scoped token digest before launching
   one native session. Registration atomically enforces one open writer per execution and
   the persisted dispatch Building and Total limits across all repositories. Dispatch pause stops new admissions.
   A known local launch blocker reported by a bounded runtime readiness check excludes that Captain
   from new reservations, leaving existing bindings and other eligible Captains available. A native
   execution failure after confirmation is recorded on the item and recovered in the same binding.
3. The writer uses an isolated item worktree, reads repository instructions and performs
   its stage. `phx work` submits progress, result/evidence or a focused question using the
   credential in the item's Git directory. Never expose it in chat or commits.
4. Accepted results end one attempt and open the next runnable stage for the same writer.
   The writer remains registered across input, external, retry and dependency waits.
   After a reply or satisfied prerequisite, `work next` resumes when eligible. Keep working until a real
   blocker or verified completion, not merely a stage boundary.
5. The reconciler independently observes GitHub and posts timestamped facts/flags. It
   does not launch/stop sessions or require a worker attempt. Its only GitHub writes are
   the [source issue closure](docs/work-items.md#source-issue-closure) comment and close
   for a qualifying verified merge; changed, reopened or uncertain cases follow that contract.

During an attempt-free delivery external wait the bound writer may still ask a versioned
question; see [delivery blockers](docs/writer-operations.md#delivery-blockers).
Event-driven coordination follows the [worker event policy](phalanx/prompts/worker.md#bounded-optimization-and-decisions).
Deployment and adoption use [the deployment guide](docs/deployment.md#standing-authority-for-compatible-upgrades).

## Development lifecycle state machine

[STATE_MACHINE.md](STATE_MACHINE.md) is authoritative, including its Mermaid diagrams.

| Stage | Advance when | Recovery |
| --- | --- | --- |
| `development` | Candidate committed with repository checks performed. | Retry transient failures or ask a focused question; preserve local work. |
| `self_review` | Exact candidate reviewed against scope and repository rules. | Findings return to development; bound repeated no-progress cycles. |
| `publication` | Writer pushes/opens or reuses one PR at the explicit base, honoring target and draft ceiling; submits primary URL. | Reconcile uncertain effects before repeating writes. Never reuse a PR merged by an earlier execution. |
| `delivery` | Trusted reconciler verifies requested draft, ready or merged output. | Writer fixes failing checks, feedback/conflicts on the same PR; closed without merge asks a Captain for direction. |
| `report_drafting` | Content-addressed Markdown draft stored. | Preserve evidence and handoff. |
| `report_review` | Exact stored draft and supporting evidence verified. | Return findings and reviewed revision to drafting. |
| `report_storage` | Reviewed artifact and terminal reference committed atomically. | Server retries storage independently, without redrafting. |

A ready primary head on the target base with required checks green, no feedback and no
conflict satisfies ready-only work. Checked-in work records that milestone and waits for
GitHub merging. A verified merge by anyone, via merge/squash/rebase, into the target completes
either target, including draft-mode work. Record exact final head, merge commit, time and
verified method. An owner merge after ready-only completion releases check-in dependents.
A verified primary PR merge raises a flag for review if the execution target is not
`checked_in` at reconciliation. The flag does not attribute the merge or change delivery, and
closes when a Captain or the owner [records the outcome](docs/work-items.md#review-a-flagged-merge).
A merge into another base needs an owner decision. Never replace a closed primary PR silently.

**D1:** writers perform Git/GitHub writes under repository rules and credentials.
**D3:** trusted local checks are reconciler flags, not a Phalanx gate. Writers still run
repository checks; GitHub checks, reviews and rulesets gate merging. Provider failures produce
no false observations and back off independently by repo.

The reconciler uses its own minimal `reconciler.json`, not an execution-runner config.

### Execution status and recovery

- Status is `queued`, `running`, `waiting_for_input`, `waiting_for_external`, `completed`,
  `failed` or `cancelled`, separate from stage. Every open state has an action, resume
  trigger or recovery path. Persist wait reasons; reconciler observations advance delivery waits.
- `active_overdue` is a read-time flag after 90 minutes from the first persisted attempt
  ([flags.go](server/internal/application/flags.go)); overdue development appears as investigation
  work on Captain wakes until the stage advances. It adds no gate, deadline or cancellation.
  An owner-directed [work hold](docs/writer-operations.md#work-holds-before-delivery) before
  delivery is excluded, along with pickup, until it is cleared. A delivery execution waiting
  on a [recorded external hold](docs/writer-operations.md#delivery-blockers) without Building
  capacity is likewise excluded from overdue accounting and `no_progress`. A hold without a
  [named owner and reason](docs/writer-operations.md#holds-and-overdue-work) stays flagged.
- Results require the current writer binding, attempt, stage and expected version. A
  writer token has no timed expiry. Ended/replaced writers and stale attempts cannot submit.
  Retryable mutations are idempotent; reconcile uncertain remote effects first.
- Questions save prompt/options/default/handoff. Steering and independent-review events
  preserve the active question and any decision head while advancing the execution version.
  Replies and head-bound retirements still require the current version and close the wait.
  A reply records its author and queues the same stage. Captains answer routine questions
  from scope/repo evidence and record `answered_by: captain`; owner is the default. Blocking owner questions follow the
  [Captain's child-session policy](phalanx/prompts/captain.md#owner-decisions); an item's
  input wait does not pause Captain coordination.
- A lost launch response is recovered through the same reservation by full-nonce native
  inventory, never a second create; see [launch recovery](docs/direct-sessions.md).
  Stale/unknown session status is a flag, never proof it stopped.
- Replacement names the current writer and attests the exact session stopped after
  preserving local changes, checkpoints and external effects. Revocation and replacement
  are atomic. Never discard work or start a second writer to repair a lost response.
- Retry transient failures with bounded backoff; bound repeated identical findings and
  ask for input with evidence when recovery cannot progress. Keep unrelated work moving.
- Cancellation stops new work and reconciles in-flight effects before finalization.
  Rerun creates a linked execution with explicit target, preserving all prior history.
  Report finalization is durable, retryable and independent of dispatch pause.

### Wake signal recovery

Verify live authority, writer binding, and wait state before acting. Wake signals
do not clear holds or bypass gates.

- `resume_trigger_met`: All referenced PRs are merged or closed. Check any non-PR
  conditions and distinguish a merge from a closure without merge. Ask the retained
  writer to resume only when the actual prerequisite is satisfied.
- `writer_stalled`: Check native activity and actual progress. Unblock or wake the
  retained writer, or follow the Captain prompt's *Launch identity/recovery* if
  replacement is warranted. Record a concrete next action if work cannot proceed.
- `resume_trigger_observation_errors`: Investigate failed lookups; unreadable PRs
  do not count as closed.

Set `writer_stall_seconds` in `shift.json` to a positive integer (default: 1800).
The clock uses the most recent binding, queue eligibility, stage advancement or
recorded progress. Pending Building requests suppress the signal only while
the server would deny acquisition.

The wake checks PRs in registered GitHub repositories using `PHALANX_GITHUB_TOKEN`.
Prefer `https://github.com/OWNER/REPO/pull/NUMBER`; registered `repo #NUMBER` and
`OWNER/REPO#NUMBER` also work. Bare `#NUMBER` uses the last explicit repository
or, if none precedes it, the item's repository.

## Runner and agent interface

Captains use their runtime's native tools to create visible sessions; the core assumes no
runtime's tool names or behavior and records session IDs/links and nonce evidence. The
[kickoff contents](docs/direct-sessions.md) include the stage/result contract and a prepared
checks environment; a missing one is an explicit gap, not permission to borrow or install.
Writers submit JSON outcomes: `succeeded` with stage evidence, `changes_required` with
revision-bound findings, `needs_input` with question/handoff, or `failed` with reason and
partial artifacts. A Captain withdrawing a stopped writer on a verbatim provider
quota/rate-limit signal requeues the stage and pauses only that provider scope
([provider exhaustion](docs/work-items.md#report-provider-exhaustion)). Only the server applies transitions and closes the execution. Report
review and storage always reference the exact immutable draft revision.

Captain operation follows [the single shift/handoff reference](docs/direct-path.md#captain-shifts-and-handoff);
the [API reference](docs/api.md#captain-workflow-reinforcement) defines reinforcement and telemetry fields.

Scribe identifies each Captain by registration, native runtime and the short hostname its
client reports. Open rows show the Captain bound to the current open writer, including
when work is waiting. Items without an open writer are unassigned. Reassignment appears
when the server updates that binding or registers a replacement writer.

## Settings and dispatch gates

- Exactly two persisted writer limits: `max_building_writers` (Building, initially 5) and
  `max_writers` (Total, initially 10 on new installs). Owners edit either or an atomic pair
  in Scribe or the dispatch settings API, with integer bounds 1..2147483647 and Building <=
  Total.
  Intents and waiting registered writers count toward Total; unregistered queued work and ended
  writers count toward neither. Building is an allocation, not an execution stage:
  development, self-review, substantial local tests and coding/validation fixes require it.
- Registration atomically enforces Total, plus Building for building work, and one open writer
  per item. Building stages need an allocation before an attempt opens, including recovery
  from delivery to self-review; a capacity wait retains the writer and Total.
- Successful self-review releases Building in the stage-result transaction while the writer
  retains Total; publication and external CI/review consume only Total. Publication/delivery
  rework reacquires Building first: a full request persists and waits without preemption, and
  eligible waiting PR fixes reserve one free slot each in request order. New Building work
  can use any unreserved slot. An unclaimed request expires two minutes after it was made;
  status reports expiry and the next acquisition attempt reports that it rejoined at the
  end of the queue. Captain status and Scribe list active reservations with writer, request
  age and reserved slots. Fenced `capacity delivering` releases
  Building and records the reviewed handoff head; a mismatched open head waits visibly, and
  ending, withdrawing or replacing the writer clears the handoff. See the
  [writer commands](docs/writer-operations.md#writers).
- Reductions never kill or abandon existing writers; they block affected admissions until usage
  permits them. Owner settings persist across reload/restart; charter concurrency keys are
  rejected. No delivery quota, per-stage limits or alternate authoritative settings exist.
- Pause blocks new registrations/attempts while existing progress/results continue.
- Scoped pauses cover one Captain runtime/account. An owner quota threshold may apply them from
  verified provider quota observations; see [quota monitoring](docs/work-items.md#provider-quota-monitoring).
- Captains consider repo mappings, charter scope, dependencies and retry time.
- A Captain registered with read-only workspace placement can Scout with its normal scope
  but is not eligible for pickup or new writer reservations. Writable Captains dispatch
  under their own registration; a native wake hint grants no authority.
- Every Captain heartbeat/status/wake computes `launch_deficit` as the nonnegative minimum
  of unreserved free Building slots, free Total slots and eligible scoped pickup count, with a required
  fill action when positive. Filling it is the first operational obligation of each wake,
  before reactive blocker coordination; see the canonical Captain prompt for recovery and authority.
  `shift launch --fill` reserves up to that deficit through existing fenced per-item admission,
  returning each kickoff/session name. The runtime creates/confirms the native sessions.
  `shift wake` immediately reports eligible queued work with idle Building and Total capacity;
  paused, held, dependency-blocked and scope/readiness-blocked work is not eligible.
  Pickup candidates rank eligible work by urgent/normal/low intake priority, preserving
  execution creation order and stable execution ID within each priority.
- Never infer server admission from board counts. The server checks current durable
  prerequisites and fencing atomically at registration/attempt time.

## Worktrees and queue selection

Use isolated worktrees and deterministic item branches, allowing independent jobs in the
same repo. Reuse an existing worktree only after verifying branch/checkpoint/local edits.
Keep unpublished changes on their host; reconcile session and outputs before replacement.
Once a checkpoint is durable, another authorized host can fetch it and resume with the
handoff. Multi-device execution and handoff remain P2.

## Parallelism and recovery

Idempotency prevents duplicate posts, not all similar work. Similarity alone should not
block independent items. Preserve one primary PR and surface duplicates after bounded
publication reconciliation; prefer possible duplicates to silently losing the deliverable.
Reconcile uncertain merges before retrying. Never overwrite foreign pushes. Coordinate
known overlaps through explicit dependencies rather than a global one-writer-per-repo rule.

## Interdependent work

Dependencies can cross repos and name upstream `report`, `ready_for_check_in` or `checked_in`
milestones (check-in is the default). Validate self-links/cycles atomically. Bind each attempt
to exact upstream execution/output revisions. Ready-only output cannot satisfy check-in;
failed/cancelled disposition reports cannot satisfy successful report dependencies.

Keep unmet reasons visible. Refresh dependents in bounded batches on upstream change and
check durable evidence again at attempt assignment. Owner steering of queued context and
dependencies is versioned; active work cannot silently receive revised instructions.
Campaign planning/decomposition and automated replanning remain later work.

## Server and deployment

One standalone HTTP API owns the relational queue, attempts, history and reports; clients
never write its store directly. Local config, checkouts, credentials and worktrees remain
on their host. Storage tuning and Python version support live in [the implementation map](docs/architecture.md)
and [install guide](docs/install.md). Server credentials distinguish owner/runner roles; scoped
writer credentials fence item work.

The store creates its schema only on empty databases; schema changes follow
[AGENTS.md](AGENTS.md#design-priorities), without migration machinery or live-data resets.
Keep storage-specific code localized. Clients initiate outbound requests, so their repos need
not be exposed. Phone intake will use the same authenticated create endpoint.

## Users and workspaces

Build for people alone or in teams on a shared server. V1 runs one implicit workspace with
static owner/runner credentials; ship multi-user features in separate slices.

- **Workspace:** tenancy boundary owning repos, items, executions, runners, settings,
  questions and reports. Future queries/writes must scope to caller workspace and prove
  isolation in tests; introducing tenancy preserves existing data in a default workspace.
- **Users/roles:** provider identity and subject with verified email for display/invitations;
  Google ([sign-in](docs/google-sign-in.md)) already grants owner or viewer. Owners manage membership/repos/runners/dispatch, members file
  work/reply/act, viewers read. Add finer permissions only for a concrete need.
- **Attribution:** record requester, reply author, steering actor and Captain decisions.
  Questions go to requester and workspace owners; "Needs you" means the current user.
- **Credentials:** people use sign-in or hashed, revocable workspace-scoped personal API
  tokens; runners register with their own ID-bound token. Keep static tokens for bootstrap.
- **Local ownership:** checkouts/Git credentials stay with their owner, never the server.
  Captains use their own workspace's credentials and authority.
- **Fair sharing:** writer budgets belong to each workspace; add server-side workspace
  rate/storage limits when hosting multiple workspaces.
- Billing, enterprise SSO and cross-workspace sharing are not yet planned.

## Operator view

Scribe is the paginated local board: open work first, then recently closed and full history,
with stage/status, repo, age, wait reason/action, writer/session, PR, timelines and stored
reports, plus dashboard-authorized intake and writer-limit settings. Only what the owner must settle is highlighted.
Routes, local-board authorization, form and rendering rules live in [DASHBOARD.md](DASHBOARD.md),
[the operator work board](docs/work-items.md#operator-work-board) and [the API reference](docs/api.md).

## First milestone

Demonstrate concurrent visible sessions across repos, report and PR delivery, feedback/conflict
recovery, authorized merging, interruption/question recovery and backlog visibility. Validate
the local operating envelope before multi-device handoff. Native-session acceptance
is in [pilot acceptance](https://github.com/caltseng/phalanx/blob/36de28ec60d69f4c9753ade9664ce97ce12e3ea7/docs/decisions.md#direct-session-pilot-acceptance).

## Design questions

| Decision | Starting proposal |
| --- | --- |
| User notifications | API inbox first, then one channel per user linking the item. |
| Intake authority | Many users/workspaces with owner/member/viewer roles; implicit workspace first. |
| Report storage | Small immutable reports in the backend; revisit for large artifacts. |
| Coordination strictness | Per-item fencing, isolated worktrees and explicit dependencies; narrower coordination only for real collisions. |
