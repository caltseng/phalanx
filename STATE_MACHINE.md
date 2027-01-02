# Phalanx work item state machine

The transition tables and rules here are authoritative. The Mermaid diagrams
illustrate them. An execution has a **stage**
(what happens next) and **status** (whether it can happen now). The server owns both.
One registered writer remains with its item; each attempted stage is separately fenced.
The [architecture diagrams](docs/architecture.md) show which component performs each
operation. The server verifies delivery from reconciler observations; it does not
perform the writer's Git/GitHub writes.

## Lifecycle stages

```mermaid
flowchart TD
    accTitle: Direct PR and report lifecycle
    accDescr: One writer develops, self-reviews and publishes a primary PR. Reconciler observations verify delivery. Reports use drafting, exact-revision review and server storage. Findings loop back without a separate PR executor.
    Start([New execution]) --> Kind{Output type}
    Kind -->|Pull request| Dev[Development]
    Kind -->|Quarantine monitor| Soak[Writerless development wait]
    Soak -->|Threshold reached or failure attributed| Dev
    Kind -->|Field report| Draft[Report drafting]
    Dev -->|Candidate commit| Self[Self review]
    Dev -->|Linked flaky flag resolved; evidence report stored| Done
    Dev -->|Explicitly allowed no change; evidence report stored| Done
    Self -->|Changes required| Dev
    Self -->|Exact candidate reviewed; release Building| Publish[Publication]
    Publish -->|Primary PR URL recorded| Deliver[Delivery: API verifies observations]
    Deliver -->|Checks, feedback or conflict; acquire Building| Fix[Writer fixes same PR]
    Fix -->|Local checks complete; release Building; push| Deliver
    Deliver -->|Draft head changed| Self
    Deliver -->|Verified requested target| Done([Completed])
    Draft -->|Stored draft revision| ReportReview[Report review]
    ReportReview -->|Changes required| Draft
    ReportReview -->|Exact revision reviewed| Store[Report storage]
    Store -->|Server stores exact reviewed artifact| Done
    Done -.->|Ready output: later verified owner merge enriches output| Done
```

| Stage | Required event or evidence | Next stage or disposition |
| --- | --- | --- |
| `development` | Scoped changes committed as a recoverable full candidate SHA. Repository checks and instructions apply. | `self_review`. Reconcile existing branches/PRs before repeating writes. |
| `development` (linked flaky-test investigation) | Current writer submits `flaky_resolved` for the exact flag in the goal with a `not_flaky` or `already_fixed` verdict and same-repository run evidence. | Complete with a stored report, not `checked_in`; clear the linked flag in the same transaction. |
| `development` (verified no-change allowed) | Current writer submits `no_change` with the inspected base SHA, candidates considered and why retained, and checks run. The item's acceptance criteria explicitly authorize this outcome, and publication has never been attempted. | Atomically store the evidence report, complete as `no_change`, and retire the writer and its capacity. Do not satisfy PR milestones. |
| `self_review` | Review the exact candidate against the request, correctness and repository rules; record notes and reviewed candidate. | `publication` on success; `development` with findings for changes. |
| `publication` | Writer pushes the prepared branch and opens or reuses one PR with the explicit target base. Honor publication mode and current target. Report its URL; it must belong to the registered repo and not be a PR merged by an earlier execution. | `delivery`, waiting for trusted reconciler observations. No `changes_required` here: fix the same PR during delivery. |
| `delivery` | Trusted timestamped GitHub observation of the recorded primary PR and exact head. GitHub wins over cached facts. | Verified requested target completes. Failed/pending checks, feedback, conflict, changed head or wrong base remain visible waits/flags for the writer. Closed without merge asks a Captain for direction; a reply queues delivery. |
| `report_drafting` | Submit recoverable Markdown; server stores a content-addressed draft. | `report_review`. |
| `report_review` | Check exact draft against the request, evidence and links; submit its revision. | `report_storage` on success; `report_drafting` with findings otherwise. After two revision rounds that return the same draft and findings, pause drafting for a Captain reply. |
| `report_storage` | Submit the reviewed revision; store it idempotently. | Complete atomically with the report. Retry storage without redrafting. |

Report stages retain Building. An explicitly authorized isolated
[evidence probe](phalanx/prompts/report-probe.md) is not a
publication transition and does not change the report output or delivery ceiling.

The report-review guard compares consecutive returns by content-addressed draft revision
and exact findings. A changed revision or findings starts a new streak. A reply
also resets the streak and resumes drafting with the latest findings.

### Publication and delivery targets

Writers merge or enable auto-merge **only** for the current `checked_in` target after the
[merge decision gates](docs/writer-operations.md#merge-decision-before-auto-merge) pass.
The writer pre-merge check refuses a required independent review without an `APPROVE` verdict
for the registered primary PR's exact final head. The same check guards a
[host-side merge](docs/sandboxed-publication.md#merge-from-a-sandboxed-writer), which the owner must allow. A `ready_for_check_in` item is never merged
by its writer. Steering between PR targets is allowed while open, including delivery. New work on a
completed item requires a rerun.

An open primary PR on the correct base, ready for review, at a head whose required checks
are green, with no unresolved feedback and confirmed mergeability reaches `ready_for_check_in`.
That completes ready-only work, or records the milestone while checked-in work awaits merging.
Requesting writer Building capacity for delivery rework revokes existing readiness. While
rework is pending, or until the observed PR head matches the reviewed publication handoff,
an unmerged observation cannot establish readiness or release a ready-dependent at claim time.
If an older server left readiness recorded during rework, a matching reviewed handoff refreshes
dependent eligibility immediately. Releasing a writer without a matching handoff does not
restore fenced readiness; it must be established by a new observation.
Required ready checks come from trusted policy. Missing policy/checks wait visibly; they
cannot invalidate an actual verified merge.

With `publication_mode: "draft"` the writer never promotes or merges. Delivery completes only
when the reconciler verifies the primary PR open, unmerged, draft, on the item branch or a
registered non-default primary bound to its applicable candidate/handoff head,
at the self-reviewed candidate and target base. It records `draft_published`, with no
`ready_revision`, and satisfies no ready/check-in prerequisite. A changed head queues
`self_review` for the observed candidate; a wrong base or ready PR keeps waiting.

A verified merge into the target by **anyone**, via merge, squash or rebase, completes either
PR target. A merge commit must contain the final head as its second parent; a single-parent
squash/rebase commit must be reachable on the base with the PR's verified final head. No
Phalanx merge intent is required to record a real merge. For a required independent review,
reconciliation flags missing prior exact-head approval or timestamp ambiguity separately,
without discarding the merge receipt or inferring who authorized it. Other merge/close outcomes follow the
[observation contract](docs/direct-sessions.md#github-reconciliation). An owner merge after
ready-only completion releases checked-in dependents when observed. Older observations cannot
overwrite newer facts except a merge.

Trusted local checks are reconciler flags, not a Phalanx gate (D3). Writers follow repository
checks; GitHub reviews, checks and rulesets gate merging. Optional post-merge deployment
observations show on the closed item and are flagged only on failure or after 24 hours pending;
they are not stages or delivery gates.

The deterministic item branch constrains pre-publication discovery, not the name of an
already registered primary PR; see the
[observation contract](docs/direct-sessions.md#github-reconciliation).

### Closed execution history

Historical timelines may show retired stage names; they are not runnable.

A completed direct `ready_for_check_in` execution also accepts `pr_observed` for its primary PR.
If it merged into the target at the verified ready head, or the reconciler proves that head is an
ancestor of the merged PR head, the server enriches the existing final PR output with the final
revision, merge commit and GitHub's `merged_at`. Status stays `completed`, target stays unchanged,
and the board outcome becomes `checked_in`. This idempotent terminal enrichment refreshes
dependent eligibility in the same transaction. An open PR, closed-unmerged PR, wrong base,
unrelated head, draft output, or already-recorded merge never changes terminal state.

## Execution status

```mermaid
stateDiagram-v2
    accTitle: Execution status, separate from lifecycle stage
    accDescr: Queued work starts a fenced attempt. Questions wait for replies and delivery waits advance on GitHub observations. Completed, failed and cancelled executions retain exactly one output.
    [*] --> queued
    queued --> running: Named writer attempt
    running --> running: Next runnable stage, new attempt
    queued --> waiting_for_input: Decision needed
    running --> queued: Retry delay, paused continuation or provider exhaustion
    running --> waiting_for_input: Question
    running --> waiting_for_external: External result or finalization
    running --> completed: Output verified
    waiting_for_input --> queued: Reply or exact-head rework
    waiting_for_external --> waiting_for_external: Record or clear ready-delivery wait
    running --> waiting_for_external: Record or replace a ready-delivery hold
    queued --> waiting_for_external: Work hold before delivery
    running --> waiting_for_external: Work hold on the open attempt
    waiting_for_external --> queued: Work hold cleared at the same stage
    waiting_for_external --> queued: GitHub observation requires self-review
    waiting_for_external --> waiting_for_input: Owner action
    waiting_for_external --> completed: Output verified
    queued --> waiting_for_external: Cancellation finalization
    waiting_for_input --> waiting_for_external: Cancellation finalization
    waiting_for_external --> failed: Failure report stored
    waiting_for_external --> cancelled: Cancellation report stored
    queued --> completed: External delivery verified
    waiting_for_input --> completed: External delivery verified
    waiting_for_external --> completed: External delivery verified
    cancelled --> completed: External delivery repair
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

| Event | Server behavior |
| --- | --- |
| Registration and attempts | Check expected version, eligibility, dispatch pause and prerequisites; verify the scoped token and pin exact upstream outputs. Building and Total are enforced per [SPEC settings](SPEC.md#settings-and-dispatch-gates); capacity never changes lifecycle stage or merge policy. |
| Valid result | Check attempt, writer binding, version, stage and evidence. Record outcome and history atomically; end that attempt. Open the next runnable attempt for the same writer or retain the writer through the wait. Old attempts/tokens cannot advance state. Attempt-free controls are limited to delivery waits and questions and pre-delivery work holds, never successful stage results. |
| Paused dispatch | A global pause blocks new registrations and attempts, including explicit next requests and automatic continuation by an already bound writer. Existing attempts can post progress/results; the same writer can claim the next runnable attempt after resume. A scoped pause blocks only new registrations in that scope. |
| Provider exhaustion | Only a stopped-session Captain withdrawal carrying a verbatim provider quota/rate-limit signal qualifies. Atomically requeue the open attempt at its stage without counting a retry, record the signal and checkpoint, pause only that runtime/account until the reported reset, and end the writer so an unpaused Captain registers the next one. See [provider exhaustion](docs/work-items.md#report-provider-exhaustion). |
| Prerequisite satisfied | Re-evaluate durable milestones in bounded batches and at claim time. Unrelated items remain runnable. Failed/cancelled upstream work never qualifies through its disposition report. |
| Human judgment | Save question/options/default/handoff and notify. A bound writer in attempt-free `delivery`/`waiting_for_external` may submit versioned `needs_input` through the same result route without an attempt, transitioning to `waiting_for_input` and Needs-you without changing allocations. Refuse stale versions, stops/finalization and open attempts; do not renew an already-open question. Captain replies record `answered_by: captain`; owner is the default. Reply queues the same stage, retaining its writer and context; `work next` opens the fresh attempt. An obsolete, explicitly head-bound ready-delivery release question can instead be retired with that head, exact question version and evidence; rework still requires Building and retirement does not record a reply. |
| Repository pickup | A registered repository without an eligible runner stays queued with a checkout, placement or trust reason. |
| External wait | Store the delivery or finalization reason and resume trigger. The bound writer can record or replace a ready-delivery hold on the current candidate while running or waiting, using its current attempt if one is open. Clearing the hold is attempt-free. An execution waiting on a recorded delivery hold that names its owner and reason is not flagged overdue or stalled; open-PR readiness cannot complete while held. A verified target merge still completes; report finalization retries independently. |
| Work hold | Before delivery, the bound writer (version-checked; with its open attempt, or attempt-free on queued or held work) or an acting Captain (version-checked, no open attempt) records an owner-directed reason and resume trigger in `external_hold`, moving the execution to `waiting_for_external` at its stage. Held work is outside pickup and `active_overdue`. Clearing the hold requeues the same stage for the retained writer. See [work holds](docs/writer-operations.md#work-holds-before-delivery). |
| Interrupted writer | No timed expiry. Verify native state, exact session and preserved local work. Discover uncertain launch by nonce before launching. Replacement must name the current writer and attest it stopped; atomically transfer allocations/pending requests and revoke the old credential. |
| Owner handoff | Owner-only and keyed. Moves coordination of chosen nonterminal items, or a source Captain's whole shift, to a live, active Captain; stage, status, version, attempt, wait, question and writer binding stay as they are. While that Captain is live and active, others cannot register, replace, withdraw or hold the writer. An inherited writer ends or is replaced only after its recorded state is `stopped`, which its launching Captain may still report; that Captain itself ends it under the ordinary rule. See [owner handoff](docs/direct-sessions.md#hand-work-to-another-captain). |
| Repeated lack of progress | Bound retries/repeated findings and ask for a decision with prior attempts and next action. Silence and stale-progress flags alone do not authorize replacing a writer. |
| Cancel requested | Atomically drop, replace, or cascade-cancel open dependent edges, or reject with the affected item IDs. Stop new work and reconcile in-flight effects; confirm the exact worker stopped. If a merge succeeded, record it rather than claiming cancellation. Store a disposition report when needed. |
| External delivery | Owner or acting Captain, version-checked, with no active writer or open attempt, records a verified merge of a `checked_in` item's work made outside Phalanx. Completes as delivery would, with actor, reason and merge evidence in the timeline, and releases dependents. Repairs a `cancelled` execution only with explicit `repair`. |
| Finalize report | Persist terminal intent, then store/reuse exact artifact and close atomically. Retry independently of pause. |
| Rerun | New linked execution with explicit target; preserve old history and reconcile existing outputs before repeating effects. |
| Quarantine soak | Ready `checked_in` intake or a closed item's rerun may start writerless in Development / Waiting for external. Versioned first-attempt batch observations advance exact test/runner streaks. An attributed failure or completion of every streak queues Development for investigation or re-enablement, respectively. |

Delivery retains a live writer even without an open attempt, including in `waiting_for_input`
and after its reply. A stopping writer can confirm after reconciling effects; otherwise the
Captain verifies the exact session is stopped and withdraws it with `stopped=true`. An external
wait with no active attempt or open writer finalizes immediately. A verified primary-PR merge
into the target observed before stop confirmation completes delivery instead of producing a
cancellation/failure report.
After cancellation or failure, the reconciler watches only the registered primary PR
and only if its observation history has no closure for that PR. It discovers these
executions with the closed execution list's `pending_terminal_pr=true` filter.
The first observation of a merge after the stop raises `merge_after_execution_stopped`
without altering the execution, its final output, or its dependency milestones.
Repeated merge observations for stopped executions do not re-raise merge flags.

Completed `ready_for_check_in` executions remain in the reconciler's ready scan only
until their primary PR is observed closed or merged. The reconciler discovers them with
the closed execution list's `pending_ready_pr=true` filter, which drops settled rows on
the server before the page limit when the latest observation matches the current primary PR
and shows it closed or merged. Repeated observations of a merge already recorded for that
execution and PR do not re-raise `merge_outside_check_in_target`.
If a successor checks in the same PR, merged head and merge commit with a recorded
independent approval that verifiably predates the merge, reconciliation does not
raise `merge_outside_check_in_target` or `independent_review_gate_violation` on
the predecessor. The flag view re-evaluates existing flags against the same evidence.
Otherwise flags about a past merge close only when a Captain or the owner records a review
outcome. That appends `merge_flag_reviewed` to the history without changing the execution's
state, and the same merge cannot raise the flag again.

A required checkpoint that exists only locally pins recovery to that host until safely preserved.

## Final output guard

- Every `completed`, `failed` or `cancelled` execution has exactly one final output.
- Successful PR work records verified PR/head and the merge commit for checked-in delivery.
  Draft-only completion is distinct from ready delivery. Successful report work records the
  reviewed Markdown.
- Verified no-change PR work records a stored evidence report marked `verified_no_change`,
  not a PR or a cancellation.
- Failure/cancellation without the requested output stores a disposition report: last stage,
  attempts, reason, partial artifacts and useful recovery action. It can link a partial PR.
- Store output and terminal status together. A storage outage leaves retryable finalization,
  never a closed row without output; retries back off and then show the blocker. Owner
  `retry-finalization` uses the current expected version. A complete
  database outage leaves the intent due and logs the storage error.
