# Writer operations

The [worker prompt](../phalanx/prompts/worker.md) is the authoritative writer/delivery
policy. Print it with `python -m phalanx shift prompt worker`; generated kickoffs substitute
the item's identity, configured commands, checks environment and publication instructions.
Kickoffs include the item's accepted context; retained writers recover it through the
existing scoped status command under the [task-context policy](../phalanx/prompts/worker.md#task-context).
Use [Direct path](direct-path.md) for installation and Captain commands, and
[architecture](architecture.md) for API/execution-host boundaries.

## Delivery blockers

For a known external blocker during attempt-free ready delivery, record the responsible
role, blocker and observable resume event with `phx work wait --version <version>
--actor "<role>" --reason "<blocker>" --trigger "<event>"`. Verify the prerequisite
before `phx work wait --version <version> --clear`. For missing release or deployment
authority, use `work question` instead. Keep auto-merge off during a substantive hold.
If the blocker is already known when publishing, include `wait.reason` (with the role)
and `wait.trigger` in the successful ready publication result alongside `pr_url`.
The server records the hold and primary PR together, before reconciliation can complete
delivery. Ask any associated release question after registering the PR.

Use `work question --decision-head <full PR head>` only for a release decision that
would cease to apply if that exact head needs rework. When review finds changes or a
superseding head requires rework, use `phx work resume-rework --version <active question
version> --decision-head <question head> --reason "<evidence and required rework>"`.
Obtain Building before editing. Do not retire a still-applicable or unbound question,
or one involving standing authority, trust, privacy or hard contracts. Re-ask any required
decision for the new head. Clearance and retirement grant no authority; obtain fresh
independent approval and CI as required.

### Attempt-free delivery results

Use the bound writer, `stage: "delivery"` and exact `expected_version`; omit `attempt_id`.

- `needs_input` opens a question during `waiting_for_external`. A head-bound release
  decision requires ready mode and the current candidate SHA in `decision_head`.
- `external_wait` records `wait.reason` (including responsible role) and `wait.trigger`
  in `state.external_hold` during ready `waiting_for_external`; omit `wait` to clear it.
  The hold survives separate questions and rework. It prevents open-PR readiness from
  completing delivery but never hides a verified merge.
- `question_obsolete` during `waiting_for_input` requires the question's `decision_head`
  and `wait` with evidence and resume trigger. It queues the same writer without recording
  a reply. Unbound questions still need a [normal reply](work-items.md#answer-a-waiting-item).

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
```

Capacity transitions are fenced by writer identity/allocation revision, not lease expiry.
The CLI records a publication handoff revision; a superseding head surfaces `head_drift`.
See the [capacity settings](../SPEC.md#settings-and-dispatch-gates) for server predicates.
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
Missing or stale independent approval is a writer pre-merge obligation, not a server
delivery predicate, and a recorded merge receipt is not review approval.

## Bounded performance work

The [optimization and decisions policy](../phalanx/prompts/worker.md#bounded-optimization-and-decisions)
owns the budget, evidence, hard-gate boundary and authority rules.

### Visible owner decisions during delivery

`work question` submits `needs_input`, pinning the attempt or, during an attempt-free
delivery wait, the execution version, stage and writer. The owner's versioned reply queues
the same stage and populates `last_reply`.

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
