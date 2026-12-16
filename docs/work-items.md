# Work items

File, import, inspect and answer work with the owner CLI, and watch it on the operator board. Set `PHALANX_OWNER_TOKEN` to the server's owner token. Set `PHALANX_API_URL`, or pass `--api-url` before the command, to override `http://127.0.0.1:8000`.

## File and inspect work

```powershell
python -m phalanx register example https://github.com/example/project.git
python -m phalanx intake example "Review the test coverage" --target report --key test-coverage-1
python -m phalanx intake example "Fix the gaps" --target checked_in --after <item_id>:report --priority urgent --context https://example.test/notes --accept "tests pass"
python -m phalanx inspect <item_id>
python -m phalanx cancel <item_id> --reason "Replaced by plan v2" --superseded-by <replacement_item_id>
```

Run any command with `--help` for its options. Retrying `cancel` after a lost response is safe: it is bound to the execution version it read.
Use `--reason-category superseded|duplicate|withdrawn|obsolete` to classify a cancellation.
Repeat `--superseded-by` for multiple replacement items; providing replacements defaults to
`superseded`. The `superseded` category requires at least one replacement. Replacement IDs
must identify distinct existing items other than the one being cancelled. The cancellation
API accepts the same optional `reason_category` and `superseded_by` (array of IDs) fields;
the original `--reason`-only command and API body still work without assigning a category
or linking replacements. At upgrade, the server backfills recognized historical cancellation
metadata once before serving the board. Unrecognized reasons stay uncategorized.
Use `cancel --execution <id> --version <version>` when the cancellation depends on an
earlier inspection, so it cannot apply to a changed or replaced execution.
For verified redundant intake, add `--repair-retirement` to also reject live reservations,
attempts, possible publication effects and links from dependents whose current execution
is non-terminal in the cancellation transaction. Links from cancelled, completed or failed
current executions do not block retirement and remain intact for history. New dependencies
must point to the verified replacement, not the retired intake.

Register the expected remote without credentials. Enable GitHub's **Automatically delete head branches** setting on each registered repository (`gh api -X PATCH repos/<owner>/<repo> -F delete_branch_on_merge=true`) so merged Phalanx branches, including auto-merged ones, don't accumulate; restore a deleted branch from its PR if needed. Intake targets are `report` for a stored Markdown field report, `ready_for_check_in` for a reviewed PR, and `checked_in` for a verified merge (the default). The writer merges only a current `checked_in` target after the [merge decision gates](writer-operations.md#merge-decision-before-auto-merge) pass. Reuse `--key` when retrying the same request. The [API reference](api.md#work-items-and-executions) covers the full intake body and steering.

### Deliver a PR that stays a draft

Use direct sessions and add `--publication-mode draft` to `intake` or `ingest-issue`
(API: `"publication_mode": "draft"`). This stops at a GitHub-verified draft even for a
`checked_in` target, without promotion or auto-merge. The board shows **draft only** while open
and **draft published** on completion; it does not count as ready for dependent work.
See the [publication contract](direct-sessions.md#pr-publication-and-delivery).

## Import a GitHub issue

Register the expected repository remote first, then import an issue by its number and the **Phalanx repository ID** (not `owner/repo`):

```powershell
python -m phalanx register example https://github.com/example/project.git
python -m phalanx ingest-issue example 42 --target ready_for_check_in
```

Set `PHALANX_GITHUB_TOKEN` locally with read access to the issue and its comments; it stays local and only the issue snapshot is submitted. Issue text is task context, not authority to change credentials, checkout trust, runner policy or permissions.

Repeating an unchanged import returns the original item. An edited issue or changed target returns HTTP 409: inspect the existing item, or intentionally create a new import with `--key NEW-KEY`. Imports over the goal length limit fail without creating work; file a scoped summary with `intake` instead.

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

Each Captain can report remaining quota for its own dispatch scope: the `runtime` and
optional `account` from its shift config. Phalanx records only what a supported provider
source reports and never estimates quota from tokens, history or billing multipliers.
The CLI submits all normalized buckets without clamping percentages or dropping buckets.
Invalid observations are rejected by the API with field-specific validation details.

| Runtime | Supported source | Report with |
| --- | --- | --- |
| Codex | App-server [`account/rateLimits/read`](https://developers.openai.com/codex/app-server/) for the account the local Codex CLI is signed into; verified with codex-cli 0.87.0 | `phx shift quota --captain CAPTAIN --codex-app-server` |
| Copilot SDK or CLI runtime | [`account.getQuota`](https://docs.github.com/en/copilot/how-tos/copilot-sdk/features/usage-and-billing) result, saved as JSON by the runtime agent | `phx shift quota --captain CAPTAIN --copilot-quota FILE` |
| Copilot App, or any runtime without one | None | `phx shift quota --captain CAPTAIN --unavailable "REASON"` |

The Codex collector starts `codex app-server`, initializes it, calls only
`account/rateLimits/read` and exits; it starts no thread and reads no history. Each primary
or secondary window becomes a bucket such as `codex.primary` with its window length and reset
time, and remaining is exactly `100 - usedPercent`. Credit balances are not monitored. Set the
Captain's `account` to the account that CLI is signed into; if the Captain's runtime uses a
different account, report `--unavailable` instead. `--codex-rate-limits FILE` accepts a saved
`account/rateLimits/read` result. For Copilot, each `quotaSnapshots` entry becomes a bucket
with its remaining percentage, used and entitled requests and reset date; an entitlement of
`-1` is unlimited and has no remaining percentage. The Copilot App gives its Captain no
supported quota tool, so the App reports unavailable rather than attaching to App internals.

`phx shift quota` sends the observation to `PUT /v1/captains/{id}/quota` with the runner
token. Only an active Captain with a runtime scope can report, and an observation older than
the stored one is refused. Observed snapshots need one of the two verified sources above with
its provider and at least one provider-reported bucket; unavailable ones need a reason and no
buckets. A saved result file is dated by its modification time, so an old file reports stale.
Report on every wake, including while paused, so a quota pause lifts after the provider resets.

Dispatch settings and muster status list the latest observation per scope as `quotas` and
`dispatch_quotas`, with `observed_at`, `age_seconds`, `stale` after 60 minutes and any
`applied_pause`; `shift status` lists `dispatch_quotas`, and the Scribe settings panel lists
writer capacity and each scope's quota buckets and observation age. Refreshing unchanged rows
does not announce them again. Unavailable scopes are labeled as having no supported source.

## Operator work board

Open `/operator/` on the server: the deployed HTTPS origin, or `http://127.0.0.1:8000/operator/`
locally. Sign in with [Google](google-sign-in.md) when configured, or connect with an owner
bearer token, which the board holds only in memory. `PHALANX_LOCAL_BOARD=1` skips sign-in
for direct loopback clients only; leave it unset on hosted servers, reverse proxies and
tunnels. After enabling it, confirm that unauthenticated `/v1` writes still return 401.
[Roles and authentication](api.md#roles-and-authentication) defines what each mode allows.

Scribe lists items that need you, flags, Captains, and active, queued and recently closed
work. Expand a row for its history, prerequisites, stored report and any question's exact
`reply` command. **+ / New work item** files through intake and defaults to **Merged**
(`checked_in`, a display label only); see [the form contract](../DASHBOARD.md#new-work-item-local-board).
Other actions use the CLI/API. PR and CI facts come only from reconciler observations and
stay unknown until observed.
