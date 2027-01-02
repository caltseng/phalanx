# Work items

File, import, inspect and answer work with the owner CLI, and watch it on the operator board. Set `PHALANX_OWNER_TOKEN` to the server's owner token. Set `PHALANX_API_URL`, or pass `--api-url` before the command, to override `http://127.0.0.1:8000`.

## File and inspect work

When drafting plans or acceptance criteria, follow the [intake policy](../phalanx/prompts/intake.md#own-intake)
for item-specific holds. For existing criteria, follow the [writer merge decision](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).

```powershell
python -m phalanx register example https://github.com/example/project.git
python -m phalanx intake example "Review the test coverage" --target report --key test-coverage-1
python -m phalanx intake example "Fix the gaps" --target checked_in --after <item_id>:report --priority urgent --context https://example.test/notes --accept "tests pass"
python -m phalanx inspect <item_id>
python -m phalanx cancel <item_id> --reason "Replaced by plan v2" --superseded-by <replacement_item_id>
```

Run any command with `--help` for its options. `cancel` is safe to retry after a lost response; it can
classify (`--reason-category`), link replacements (repeat `--superseded-by`), pin an inspected
`--execution`/`--version`, and retire verified redundant intake with `--repair-retirement`
(point new dependencies at the replacement). The server validates the reason category;
the CLI displays the server's error if the category is invalid.

To enroll or rerun a passive quarantine monitor, use `--quarantine-monitor` as described in
[Shared soak on `main`](flaky-tests.md#shared-soak-on-main).

### Cancelling prerequisites

When cancelling work with open dependents, choose one disposition:

| `phx cancel` flag | API field | Use when |
| --- | --- | --- |
| `--drop-dependent-edges` | `drop_dependent_edges: true` | The dependents no longer need this prerequisite. |
| `--superseded-by ITEM` (repeatable) | `superseded_by: ["replacement-id"]` | All replacements must reach the original milestone. |
| `--cascade-cancel` | `cascade_cancel: true` | Downstream work should also stop. |

Without a disposition, `POST /v1/items/{item_id}/executions/{execution_id}/cancel`
returns `409` naming the affected dependents. The disposition and cancellation intent
commit together. Retargeting requires queued dependents and rejects replacements that
cannot reach the milestone, including draft-only work for a PR milestone. Drop and
retarget do not rewrite dependents already stopping or finalizing. Cascade uses normal
stop confirmation and finalization, preserving existing stop intents and pending outputs
while continuing through their open dependents.

The open operator list reports `stranded_dependencies` for queued work when a prerequisite
cannot reach the requested milestone, such as a primary PR merged into the wrong branch.
Running attempts use their pinned inputs; stopping or finalizing work is also excluded.
Act on the Captain's `required_dependency_actions`
by rerunning the prerequisite, removing or replacing the edge, or cancelling the dependent
with its own disposition. Verify the action clears.

### Record work merged outside Phalanx

When someone merges a `checked_in` item's work by hand, record it instead of cancelling
the item so dependents receive check-in evidence. Withdraw or stop any active writer first, then run:

```powershell
python -m phalanx record-delivery <item_id> --pr https://github.com/OWNER/REPO/pull/N --reason "Owner merged it by hand" --base main
```

The CLI verifies with your `gh` login (or `PHALANX_GITHUB_TOKEN`) that the PR belongs to the
item's repository and is merged, not a draft, into the item's `target_branch` (otherwise
`--base`). The server then completes the execution as `checked_in`, records the actor,
reason and merge evidence in the timeline, flags a missing independent review, and releases
dependents. Add `--repair` to correct an execution already cancelled as obsolete; pin with
`--execution`/`--version` as for `cancel`. Captains use `phx shift record-delivery` with the
same options (no `--base`; the shift mapping supplies it).

### Review a flagged merge

A flag about a merge that already happened stays open until someone verifies it and records
what they concluded:

```powershell
python -m phalanx review-flag <item_id> <execution_id> --kind merge_outside_check_in_target --outcome "I merged it on purpose"
```

Captains use `phx shift review-flag --captain <id> --item <item> --execution <execution>
--kind <kind> --outcome "<conclusion>"`. This removes the open flag and adds the flag's evidence,
outcome and reviewer to the execution timeline. Observing the same merge again does not reopen
it, and these flags cannot be cleared without an outcome.

Register the expected remote without credentials. [Repository onboarding](install.md#onboard-a-repository-in-one-step) verifies GitHub's automatic head-branch deletion setting. `intake`, `ingest-issue` and API `repository_id` accept a registered repository ID or its GitHub `owner/name` (case-insensitive); a name resolves to the stored repository ID, and fails without creating work when no registration or several registrations match. Intake targets are `report` for a stored Markdown field report, `ready_for_check_in` for a reviewed PR, and `checked_in` for a verified merge (the default). The writer merges only a current `checked_in` target after the [merge decision gates](writer-operations.md#merge-decision-before-auto-merge) pass. Reuse `--key` when retrying the same request. The [API reference](api.md#work-items-and-executions) covers the full intake body and steering.

### Deliver a PR that stays a draft

Use direct sessions and add `--publication-mode draft` to `intake` or `ingest-issue`
(API: `"publication_mode": "draft"`). This stops at a GitHub-verified draft even for a
`checked_in` target, without promotion or auto-merge. The board shows **draft only** while open
and **draft published** on completion; it does not count as ready for dependent work.
See the [publication contract](direct-sessions.md#pr-publication-and-delivery).

## Edit queued work

Use the owner CLI to update a queued item without changing its ID, queue age, or the
items that depend on it. Changing priority still changes which priority group it ranks in.

```powershell
phx edit ITEM_ID --add-context "Use the existing test fixture" --add-accept "Cover an empty queue" --after UPSTREAM_ID:report
phx edit ITEM_ID --goal "Address the remaining gaps" --priority urgent --label coverage --target ready_for_check_in
phx edit ITEM_ID --replace-accept "Cover an empty queue" --replace-accept "Keep the existing fixture"
```

`--add-context`, `--add-accept` and `--after` preserve existing entries. To replace a
list, repeat `--replace-context`, `--replace-accept` or `--replace-after` for every
entry in the new list. Use `--remove-context` or `--remove-accept` with exact text,
`--remove-after` with the upstream item ID, or `--clear-context`, `--clear-accept`,
`--clear-after` and `--clear-label` to clear fields. To change a prerequisite's milestone,
replace the prerequisite list with the desired milestones.

The command prints before and after values for fields it changed. If another edit or
pickup wins the race, it does not overwrite that change. Run `phx inspect ITEM_ID`
and review the current state before trying again. To use the version you inspected,
pass both `--execution` and `--version`. After a lost response the CLI retries the
same fenced request once. If both responses are lost, inspect the item before editing
again. The command reports the original execution and version for comparison. An edit
pinned to that version won't apply if the item has already changed; it doesn't retrieve
the earlier receipt. Don't retry unpinned against a newer execution or version.

Use this command for queued scope changes, not for active or finished work. If the
repository or output type must change (report versus PR), file a replacement and
cancel the old item if it is still open; check downstream prerequisites first. For
active work, coordinate with the writer before deciding whether to cancel and replace.
The [API steering rules](api.md#work-items-and-executions) are unchanged.

## Import a GitHub issue

Register the expected repository remote first, then import an issue by its number and the Phalanx repository ID or its GitHub `owner/name`:

```powershell
python -m phalanx register example https://github.com/example/project.git
python -m phalanx ingest-issue example 42 --target ready_for_check_in
```

Set `PHALANX_GITHUB_TOKEN` locally with read access to the issue and its comments; it stays local and only the issue snapshot is submitted. Issue text is task context, not authority to change credentials, checkout trust, runner policy or permissions.

Intake labels timestamped comments from the repository owner or the configured verified scout
identity as owner requirements. Explicit imports label all other comments as untrusted context;
the scout does not import non-owner comments as requirements.

Repeating an unchanged manual import returns the original item. With the default issue key, an edited issue, a changed target, or a different snapshot already imported by the scout returns HTTP 409 with the existing item ID. Inspect that item; use `--key NEW-KEY` only if you intend to create a second import. Imports over the goal length limit fail without creating work; file a scoped summary with `intake` instead.

### Issues existing items cover or mention

Scout links an issue to an existing item, instead of importing it, only on a deliberate link:

- the item's `source_issue` is that issue, as `phx ingest-issue` and Scout record it; or
- one of the item's context links is exactly `Covers https://github.com/owner/repo/issues/7`.
  Use one entry per issue. The same words in a goal don't count, because goals can hold
  imported issue text.

Add the link at intake, or while the item is queued
(`phx edit <item> --add-context "Covers <issue URL>"`), before Scout first sees the issue.

An issue URL in an item's context links, or in its goal when no context link names an issue,
is only a mention if the item has no `source_issue`. The issue then waits in **Needs you**,
naming the item: approve to import it as separate work, or decline if the item covers it.
Decline also settles issues covered by running or closed items, which can't be edited. An item
filed for a different source issue never holds back the issues it cites.

**Review earlier imports.** Older servers counted a mention as coverage.
`phx shift issue-imports` (`GET /v1/issue-scout/imports`) lists, without changing anything,
imported issues whose linked item has a different `source_issue` or none. Add
`--needs-decision` to show only `looks_skipped` and `unclear` entries. `assessment` is:

- `looks_skipped`: the item only seems to cite the issue, so it was probably never worked on.
- `unclear`: the issue is the item's only issue link; read the item.
- `covered`: the item was imported under the issue's own key, or has a `Covers` link.

Nothing is imported again automatically. For an issue the Captain decides was wrongly skipped,
run the entry's `import_command`, a [`phx ingest-issue`](#import-a-github-issue) call that needs
the owner and GitHub tokens. The original link stays listed.

### Source issue closure

Manual imports and the issue scout store `source_issue: {"repository": "owner/repo", "number": 42}`.
The repository must match the registered GitHub remote. Historical issue links do not
authorize closure.

Use `Refs owner/repo#<number>` so GitHub cannot close the source issue automatically.
Writers read `phx work issue-snapshot owner/repo <number>` before publishing and merging.
When adopting this policy for retained writers, disable existing auto-merge and remove
merge-queue entries for their source-issue PRs, verify both, and clear closing keywords
before resuming them. Hold and surface any PR whose repository requires a merge queue.
For full ready `checked_in` delivery, the final head carries `Phalanx-Full-Delivery` and
`Phalanx-Issue-Snapshot` trailers. For partial work, omit both and document unresolved owner
requirements on the issue and with the Captain. See the [issue-delivery prompt](../phalanx/prompts/issue-delivery.md).
After a verified merge, older heads without a snapshot and PR body edits cannot authorize
closure. Drafts, ready-only work and reports do not qualify.

The [reconciler](direct-path.md#run-the-github-reconciler) uses its existing GitHub token
to comment with the merged PR and close the issue if it is still open and matches the
exact head's issue snapshot. The snapshot includes all comments, so even a non-owner edit
can conservatively leave the issue open. It skips issues reopened at or after the merge
and rereads issue state after checking history and content. GitHub does
not offer an atomic check and close. On an uncertain comment write, it looks for the comment
before closing and never retries the POST. It retries a definitively rate-limited POST after backoff.

After posting observations, the runner requests first pages at `GET /v1/issue-closure-discovery`
for up to ten registered, configured GitHub repositories at a time (repeat the `repository_id`
query parameter). The response maps each requested ID to its own page, including empty pages.
The runner follows each nonempty page's cursor independently at
`GET /v1/repositories/{repository_id}/issue-closures`. Older servers use that route for every
page; failed batches also fall back to per-repository reads so an isolated failure does not
block other repositories.
It acquires or reads an active claim with `claim_id` at
`POST /v1/items/{item_id}/executions/{execution_id}/issue-closure`. Adding `reserve_comment: true`
renews the claim and grants one comment attempt across takeovers. Only the active claim that
reserved the comment can release it (`reserve_comment: false`), after a rate-limit rejection.
Submit the claim ID with `outcome` (`closed`, `already_closed` or `skipped`) and `reason` to
record the final result on the timeline. Expired claims can be taken over.

## Answer a waiting item

Answer in the child linked from the Captain's notice. For an item question, you can also
run the versioned `reply` command shown in Scribe's **Needs you**. A pending question does
not stop Captain coordination. See [Owner decisions](../phalanx/prompts/captain.md#owner-decisions)
for routing and authority.

For a CLI reply, read the question inbox and use the item's IDs and version from the result:

```powershell
python -m phalanx inbox
python -m phalanx reply ITEM_ID EXECUTION_ID "Use the existing interface" --version 3 --key reply-001
```

Use `--answered-by captain` when the Captain answered a routine question itself. Reuse the same key and body when retrying after a lost response. The reply queues the same stage for the retained writer, which reads it as `last_reply` from `work status`.

## Hand work to another Captain

Run `phx handoff <item> --to <captain>` in your own terminal, or use **Hand off** in Scribe. See
[the owner flow](direct-sessions.md#hand-work-to-another-captain).

## Pause dispatch by provider

Besides the global pause, the owner can pause one Captain runtime (such as `codex` or `copilot-app`) or one account of it, so an exhausted provider does not block a funded one:

```powershell
python -m phalanx dispatch pause --runtime codex --reason "Codex quota exhausted"
python -m phalanx dispatch pause --runtime copilot-app --account team --reason "Seat limit"
python -m phalanx dispatch resume --runtime codex
python -m phalanx dispatch status
python -m phalanx dispatch pause    # global pause; `resume` without --runtime clears it
```

The CLI sends `pause_scope` or `resume_scope` (`runtime`, optional `account`, and `reason` when pausing) to the owner-only `PUT /v1/dispatch/settings`. Omitting `account` covers every account of the runtime. A Captain's scope is the `runtime` and optional `account` from its shift config, reported in its pickup heartbeat, or else the runtime of a recognized native session reference.

A paused scope removes only its Captains from an item's `pickup.captain_ids` and refuses their new writer registrations. Captains in other scopes keep claiming eligible work; an item with no unpaused eligible Captain waits with code `paused` and the pause reasons. Registered writers, including their later stages and Building acquisitions, are never ended, handed off or blocked by a scoped pause. Dispatch settings, the board overview, the settings panel, `shift status` and muster status list `paused_scopes`, each with `resume_at` (null until the owner resumes; a pause stops applying at that time). The global pause still blocks every scope.

## Report provider exhaustion

A writer whose provider refuses work for quota or rate limits is reported as exhausted, never as a generic failure, and only with one of these verbatim provider signals:

| `signal` | Provider evidence |
| --- | --- |
| `codex_error_info:usageLimitExceeded` | Codex app-server `error` notification or failed turn whose `codexErrorInfo` is `usageLimitExceeded`; the reset is `resetsAt` (Unix seconds; pass it as RFC3339) from `account/rateLimits/read`. |
| `session_error_type:quota` | Copilot SDK `session.error` whose `errorType` is `quota`; the reset is `resetDate` from `account.getQuota`. |
| `session_error_type:rate_limit` | Copilot SDK `session.error` whose `errorType` is `rate_limit`. |
| `claude_code_error:rate_limit` | Claude Code [session JSONL](https://github.com/anthropics/claude-code/issues/68816) record with `type: "assistant"`, `isApiErrorMessage: true` and top-level `error: "rate_limit"`. Use `resume_at` only if the provider gives a clear reset time. |

Other errors, HTTP failures without one of these codes and an unavailable quota read are not exhaustion: report them as `failed`. When the writer's native session has stopped on such a signal, the Captain withdraws it:

```powershell
phx shift withdraw --captain CAPTAIN --item ITEM --execution EXECUTION --writer WRITER --stopped `
  --reason "session.error quota" --exhaustion-signal session_error_type:quota `
  --exhaustion-evidence "<provider message>" --resume-at 2026-12-08T00:00:00Z
```

Only a stopped-session withdrawal reports exhaustion; a writer never reports its own, because its session would still be running when its binding ended. In one transaction the server:

- requeues the open attempt at the same stage without counting a retry, keeping the stage's evidence and recording the signal and a `checkpoint` (stage, candidate, primary PR, last progress note) in history; committed work stays on the item's branch and worktree;
- pauses the writer's runtime, scoped to its Captain's `account` when that Captain runs the same runtime, until `resume_at`. Without a reported reset the pause lasts until the owner resumes it. A reset already past adds no pause, and an existing longer or indefinite pause of that scope is kept;
- ends the writer and releases its allocations, so a Captain in an unpaused scope registers the next writer. One open writer per execution still holds, and the paused scope can take the work again once `resume_at` passes.

### Pause before quota runs out

Proactive quota pauses are off by default. The owner can set a remaining-quota threshold from 1 to 99 percent; `0` turns it off again:

```powershell
python -m phalanx dispatch quota-threshold 10
```

The CLI sends `quota_pause_percent` to `PUT /v1/dispatch/settings`. When a Captain reports a fresh [provider quota observation](#provider-quota-monitoring) for its scope with any limited bucket at or below the threshold, the server pauses that runtime and account with a `Quota: …` reason, unless a pause already covers it. A later fresh observation with every limited bucket above the threshold, or any fresh observation after the threshold is turned off, lifts only a pause quota monitoring applied; an owner pause is never lifted or rewritten. Unavailable observations, buckets without a reported remaining percentage and observations already over 60 minutes old never resume a pause, and only fresh observed buckets apply one. Without a supported quota source, exhaustion is still handled reactively, with a scoped pause once the provider refuses work.

### Provider quota monitoring

Each Captain reports remaining quota for its own dispatch scope (shift config `runtime` and optional
`account`) only from a supported provider source, never estimated from tokens, history or billing.

| Runtime | Supported source | Report with |
| --- | --- | --- |
| Codex | App-server [`account/rateLimits/read`](https://developers.openai.com/codex/app-server/) for the account the local Codex CLI is signed into (or a saved result via `--codex-rate-limits FILE`) | `phx shift quota --captain CAPTAIN --codex-app-server` |
| Copilot SDK or CLI runtime | [`account.getQuota`](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing) result, saved as JSON by the runtime agent | `phx shift quota --captain CAPTAIN --copilot-quota FILE` |
| Copilot App, or any runtime without one | None | `phx shift quota --captain CAPTAIN --unavailable "REASON"` |

Set the Captain's `account` to the account the Codex CLI is signed into; otherwise report
`--unavailable`. Report on every wake, including while paused, so a quota pause lifts after the
provider resets. Dispatch settings, muster status, `shift status` and the Scribe settings panel show
each scope's latest observation; the [OpenAPI spec](../server/internal/httpapi/contract-docs/openapi.json) defines the fields.

## Operator work board

Open `/operator/` on the server: the deployed HTTPS origin, or `http://127.0.0.1:8000/operator/`
locally. Sign in with [Google](google-sign-in.md) when configured, or connect with an owner
bearer token, which the board holds only in memory. `PHALANX_LOCAL_BOARD=1` skips sign-in
for direct loopback clients only; leave it unset on hosted servers, reverse proxies and
tunnels. After enabling it, confirm that unauthenticated `/v1` writes still return 401.
[Roles and authentication](api.md#roles-and-authentication) defines what each mode allows.

Scribe lists items that need you, Captains, and active, queued and recently closed
work. Expand a row for its history, prerequisites, stored report and any question's exact
`reply` command. **+ / New work item** files through intake and defaults to **Merged**
(`checked_in`, a display label only); see [the form contract](../DASHBOARD.md#new-work-item-local-board).
Automatic report finalization retries remain under **Queued and waiting**. When those retries
are exhausted, the run moves to **Needs you**. After fixing the cause shown in the detail,
an owner can select **Retry finalization** there. Other actions use the CLI/API.
PR and CI facts come only from reconciler observations and
stay unknown until observed.
