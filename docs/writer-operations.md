# Writer operations

The [worker prompt](../phalanx/prompts/worker.md) is the authoritative writer/delivery
policy. Print it with `python -m phalanx shift prompt worker`; generated kickoffs substitute
the item's identity, configured commands, checks environment and publication instructions.

For stale or missing tooling, use available checks or CI and notify the Captain. Captain
wake refreshes managed npm from base or Captain-reviewed origin commits; see
[registry fallback](registry-fallback.md).
Kickoffs include the item's accepted context; retained writers recover it through the
existing scoped status command under the [task-context policy](../phalanx/prompts/worker.md#task-context).
Use [Direct path](direct-path.md) for installation and Captain commands, and
[architecture](architecture.md) for API/execution-host boundaries.

## Delivery blockers

Follow the [Captain's routing policy](../phalanx/prompts/captain.md#keep-work-moving) and
the [writer's merge gates](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).
At ready publication, include any known delivery blocker (including missing release or
deployment authority) as `wait.reason` (with the responsible role) and `wait.trigger`
alongside `pr_url`. This records the hold before reconciliation can complete delivery.
Holds on work before delivery use [Work holds before delivery](#work-holds-before-delivery).
The retained writer then uses the control that matches the blocker:

- **External prerequisite:** During ready delivery, use `phx work wait --version
  <version> --actor "<role>" --reason "<blocker>" --trigger "<event>"` to record or
  replace the hold, including after a head change. Add `--attempt <ID>` if an attempt
  is open; recording the hold ends that attempt and retains the writer. After verifying
  the event, run `phx work wait --version <version> --clear` without an attempt.
- **Missing release or deployment authority:** Use `work question` after registering the
  PR. Add `--decision-head <full PR head>` only if the decision becomes obsolete when
  that head needs rework. Otherwise wait for a versioned reply.
- **Obsolete exact-head release question:** When review or a superseding head requires
  rework, run `phx work resume-rework --version <active question version>
  --decision-head <question head> --reason "<evidence and required rework>"`. Obtain
  Building before editing and re-ask any decision required for the new head. Never retire
  a still-applicable or unbound question, or one involving standing authority, trust,
  privacy or hard contracts. Resuming rework grants no release authority.

## Work holds before delivery

An owner-directed hold parks development, self-review, report or publication work with a
recorded `wait.reason` (with the responsible role) and `wait.trigger`, for example "Hold for a
fresh hosted miss". The execution moves to `waiting_for_external` with the hold in
`state.external_hold` and `state.wait`, so `wait_reason` and `resume_trigger` show on reads.
Held work leaves pickup and the `launch_deficit`, and `active_overdue` skips it until it
resumes. The writer keeps its Total slot but releases Building; `work next` reacquires
Building after the hold clears, and `work capacity building` is refused while held.

- **Writer, queued or already held work (no open attempt):** `phx work wait --version
  <version> --actor "<role>" --reason "<hold>" --trigger "<event>"`.
- **Writer, open attempt:** add `--attempt <ID>`; the attempt ends and the stage is parked.
- **Captain, no open attempt:** `phx shift hold --captain <id> --item <item> --execution
  <execution> --version <version> --actor "<role>" --reason "<hold>" --trigger "<event>"`.
  An open attempt belongs to its writer.

Both forms require the current execution version, and writers can only hold their own item.
When the trigger fires or the owner lifts the hold, the writer runs `phx work wait --version
<version> --clear` or the Captain runs `phx shift hold ... --version <version> --clear`. The
item requeues at the same stage and the bound writer continues with `phx work next`. Re-record
a changed reason or trigger with the same command.

### Failing required checks

Writers classify a red required check against their diff before debugging, following the
[flaky-tests prompt](../phalanx/prompts/flaky-tests.md) (`python -m phalanx shift prompt flaky-tests`).
`python -m phalanx work check-failure` records the classification and evidence as progress.
For an unrelated failure it also reports the structured flaky signal and, while the check is
red, records the external hold above with the quarantine item and resume trigger. One
same-head diagnostic rerun is allowed; rerunning until a pass is not. The hold never permits a
merge with a red required check. [Flaky tests](flaky-tests.md) covers detection, deduplication
and the quarantine convention.

### Delivery results

Use the bound writer, `stage: "delivery"` and exact `expected_version`.

- `needs_input` opens a question during `waiting_for_external` without an attempt. A
  head-bound release decision requires ready mode and the current candidate SHA in `decision_head`.
- `external_wait` records `wait.reason` (including responsible role) and `wait.trigger`
  in `state.external_hold` during ready `running` or `waiting_for_external`. Supply
  the writer's current `attempt_id` only if an attempt is open. The server pins
  `state.external_hold_head` to the publication handoff, or the recorded candidate
  when there is no handoff. Omit both `attempt_id` and `wait` to clear the hold during
  `waiting_for_external`. The hold survives separate questions and rework. While
  parked on it without Building capacity, `no_progress` and `active_overdue` do not
  apply. The hold pins drift reporting without hiding failures on the current PR head.
  It prevents open-PR readiness from completing delivery but never hides a verified merge.
- `question_obsolete` during `waiting_for_input` is attempt-free and requires the
  question's `decision_head` and `wait` with evidence and resume trigger. It queues
  the same writer without recording a reply. Unbound questions still need a
  [normal reply](work-items.md#answer-a-waiting-item).

## Writers

The Captain prepares an isolated worktree with `shift launch`, registers the nonce and
opens the native session. The scoped CLI reads that worktree's Git-directory credential.
The [work loop](../phalanx/prompts/worker.md#work-loop) owns continuation, capacity,
publication handoff and stopping behavior. Command forms:

```text
python -m phalanx work status
python -m phalanx work next
python -m phalanx work capacity building
python -m phalanx work capacity delivering
python -m phalanx work progress --note "Current progress"
python -m phalanx work result --attempt ATTEMPT --file RESULT_JSON
python -m phalanx work question "Decision needed" --attempt ATTEMPT --handoff "Resume context"
python -m phalanx work wait --version VERSION [--attempt ATTEMPT] --actor ROLE --reason "Hold" --trigger "Event"
python -m phalanx work wait --version VERSION --clear
python -m phalanx work check-failure --repository REPO --base origin/main --head SHA --check NAME --test TEST --run-url URL --failed-at RFC3339 --failure-evidence "Test-specific log evidence"
```

Capacity transitions are fenced by writer identity/allocation revision, not lease expiry.
The CLI records a publication handoff revision; a superseding head surfaces `head_drift`.
See the [capacity settings](../SPEC.md#settings-and-dispatch-gates) for server predicates.
PR writers who need hosted CI while still developing can follow
[Hosted CI diagnostics during development](../phalanx/prompts/hosted-ci-diagnostics.md).
Print the policy from any worktree with `phx shift prompt hosted-ci-diagnostics`.
Report stages retain Building; the narrowly authorized
[evidence probe](../phalanx/prompts/report-probe.md) does not
perform a delivery handoff or change report completion. The server does not enforce Git
side effects: repository permissions and the writer policy remain necessary controls.
Print the probe policy with `python -m phalanx shift prompt report-probe`.

This policy is effective for new report kickoffs after the updated client and prompts are installed.
Already-running writers retain their original kickoff; the Captain must relay the current
policy and any required item-specific owner authorization before a retained writer uses it.
No server deployment or capacity API change is needed for this route.

When Git resolves no `user.name` or `user.email` for the mapped checkout, preparing a
worktree writes the fallback `Phalanx writer <phalanx-writer@localhost.invalid>` to that
repository's local config so first commits succeed; global config is never changed. Set a
global or repository identity to override it. `work result` refuses a successful development
candidate that is still the commit the worktree was prepared from, before posting anything.

A writer credential stops authenticating once its writer ends or its execution closes.
The first HTTP 401, or a result response showing a closed execution, makes the CLI record
`phalanx-writer-retired.json` (the credential's digest) beside the credential; later `work`
commands with that credential stop locally with a terminal message instead of calling the
API. A new registration's credential is unaffected. `work result` resends only an unknown
outcome (no response or HTTP 5xx), twice at most, with the identical body and idempotency
key so an accepted first send replays its receipt. A 409 recorded nothing and is never resent.

### Verified no change

During development, if the acceptance criteria include `Verified no-change is acceptable.`
and you've verified them all without finding a qualifying change, submit this attempt result:

```json
{"outcome":"no_change","no_change":{"base_sha":"<full inspected commit SHA>","candidates":"<alternatives and why current behavior was retained>","checks":"<checks run and results>"}}
```

Use this for eligible audits, already-fixed or expressly deferred work, not unresolved work,
missing verification, or as a substitute for reconciling publication. This stores the evidence
report and retires the writer without a PR. Don't create an empty commit or ask the Captain to cancel.

### Stop confirmation

Attempt-free delivery alone is not a stop. Reconcile all in-flight work and external effects
before attesting with `phx work stop-confirmed --no-outstanding-effects` on a pending stop.
Then end the session; no separate withdrawal is needed. If the writer cannot confirm, the Captain
must verify that this exact session is stopped and withdraw with `phx shift withdraw --stopped`.
A verified primary PR merge into the target observed before confirmation still counts as delivered.

## Operator next steps

Operator rows for open executions carry a plain `next_step` with `summary`, `action`,
`actor` and `since`. The actor's `kind` is `writer`, `captain`, `owner`, `server`,
`github` or `prerequisite`, with an optional name, link, `session_link` and `captain_id`.
Eligible queued rows add `dispatch`, their pickup `position` `of` the eligible queue.
Dependency waits list full upstream titles, and `chain` walks the prerequisites to the root
blocker with any PR link. Rows report `item_active_started_at`. `wait_reason`,
`resume_trigger` and `pickup` stay unchanged as Captain diagnostics. Scribe item details
show the next step first, keep those fields under collapsed Diagnostics, and collapse
consecutive duplicate history events into one row with a count.

## Control-plane outages

Apply the canonical [outage protocol](../phalanx/prompts/worker.md#control-plane-outages).
For Captain-local recovery use [its shared-outage section](../phalanx/prompts/captain.md#shared-apicontrol-plane-outages).

## Publication and delivery

The [stage result contract](../phalanx/prompts/worker.md#stage-results) specifies writer
submissions. [Direct sessions](direct-sessions.md#pr-publication-and-delivery) describes
the GitHub observation interface; trusted reconciler checks use
[validation policy](validation-policy.md).

### Merge decision before auto-merge

Follow [Merge decision](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).
For a governed PR, use the direct request shown in the kickoff after a successful preflight
and verification that the credential cannot bypass any applicable protection. The request
fails instead of enqueueing. Substitute the verified PR, exact full head SHA and an allowed
merge method.

The reconciler records verified merges, including merges made or directed by the owner.
It raises `independent_review_gate_violation` for the Captain if required approval cannot
be verified before GitHub's merge timestamp. This flags missing evidence, not the actor;
later review cannot retroactively satisfy the gate. If a verdict that changes approval falls
within GitHub's reported merge second, it raises `independent_review_order_uncertain` instead.
The pre-merge command does not control external GitHub clients.
For source-issue items, `phx work pre-merge` also checks the exact local commit for a
parseable full-delivery declaration and issue fingerprint using the reconciler's parser.
The writer must still recheck the live snapshot before merging.

#### Review API

PR writer registration accepts `independent_review_charter_revision` (the validated charter's
full digest). The requirement survives writer replacement and is exposed by `GET /v1/writer`
as `independent_final_head_review`. Writer-only `POST /v1/writer/review` takes `expected_version`,
`pr_url`, the full `head` SHA, `reviewer_type` (`agent` or `human`), `reviewer_id`,
`independent: true`, `verdict` (`APPROVE`, `CHANGES_REQUIRED` or `INCONCLUSIVE`), `scope` and
`source`. The reviewer cannot be a known current or former writer on the execution.
Recording a verdict creates a server-timestamped receipt and establishes the requirement,
but does not record a GitHub approval.
With a fresh version, replaying the same verdict-specific source, reviewer, PR, head and
evidence returns its original receipt without changing verdict order. Different evidence under
the same source, reviewer, PR and head conflicts.

`POST /v1/writer/pre-merge` takes `expected_version`, `pr_url`, `head` and optional
`require_review` and `auto` booleans. A valid `require_review: true` persists even when the
gate refuses; omitting it later does not clear the requirement. When review is required,
the latest verdict for that primary PR and head must be `APPROVE`, and auto-merge is refused.
GitHub protections still apply.

### Target branch advances

For review of the same PR, head, base repository and base ref, use
`$work compare-base <old-base> <new-base> <head>` to check for path overlap. A disjoint
advance can preserve review evidence for the unchanged head, but says nothing about
integration: a new caller can break against a renamed function in another file. Overlap,
conflict, a rewrite, or an unverifiable comparison requires revalidation under the review
policy. Neither mergeability nor GitHub accepting old checks under non-strict rules proves
that the checks ran on the combination.

Keep the normal fast path when the base covered by the green checks has not moved and the
exact-head checks still apply. Pin the base covered by the tested revision, not a later tip
observed during review. If that base is unknown, do not assume it is current. After an
advance, use the repository's merge queue where supported
and permitted, so required checks validate the merge group before it lands. Otherwise, when
other gates are ready, fetch the actual target ref, refresh the PR head onto that tip and
obtain green required CI on that exact new head (or the current test-merge commit where
required). Obtain a new exact-head independent verdict where required. Escalate a required
queue that delivery policy prohibits; never bypass it.

Immediately before a direct merge, refresh GitHub's PR identity, actual target tip,
mergeability and applicable branch rules (active rulesets and legacy protection). After a
refresh, require `$work verify-integration-base <live-base> <checked-head>` against the
freshly fetched target tip and the verified PR head. The command checks ancestry, not CI;
verify the required check results separately. If the tip moved again and is not covered by
the checked head, do not merge or enable auto-merge on stale evidence, even if the paths
are disjoint. Coordinate a stable merge window rather than repeatedly refreshing. Use a
head guard for direct merge; it does not lock the base. Non-strict GitHub rules do not
prevent a base move after the final read, so do not leave auto-merge armed to wait on this
client-side check.

Run both Git helpers from the comparison checkout using the configured, verified Phalanx
client, never candidate code. They require complete history but no writer credential. If
the configured client lacks a helper, do not assume its result.

## Bounded performance work

The [optimization and decisions policy](../phalanx/prompts/worker.md#bounded-optimization-and-decisions)
owns the budget, evidence, hard-gate boundary and authority rules.

### Versioned acceptance-criteria steering

Owner-approved classification edits use versioned `PATCH` on the execution under the
[steering contract](api.md#work-items-and-executions). Send the complete criteria list from
a fresh read, retry an uncertain PATCH with its exact body and `Idempotency-Key`, reread on
409, and relay accepted scope to the retained writer.
## Host state

Host-local files are configuration, charter, credentials, worktrees, result artifacts and logs.
The reconciler uses `reconciler.json` and scratch locks/temporary worktrees, not a local database.
Upgrades do not delete unused files. Durable queue/observation state remains behind the API.
See [Resume](resume.md) and [Recovery](recovery.md).
