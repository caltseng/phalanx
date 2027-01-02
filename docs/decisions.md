# Phalanx decisions

Still-binding design calls; the owner may override any Captain decision. History is in Git.

**To record a decision, add one file to [decisions/](decisions/)** so that PRs recording
different decisions never conflict. Name it `YYYY-MM-DD-short-slug.md` and keep it under 100 words:

```markdown
# Short title

The decision, with a link to the guide that holds the detail.

Decided by: Owner, Captain or Writer (item id)
```

Cite it by linking to the file. When a decision is superseded, delete its file, or cut it to a
pointer if other documents cite it.

The numbered table below is closed: never add a row or reuse a number. Edit a row only when its
decision changes. Delete superseded rows, except stubs that other documents cite.

| # | Decision | Decided by |
| --- | --- | --- |
| 2 | The Captain answers worker and design questions with a best guess and logs them here for owner review | Caleb |
| 13 | Superseded by 98 | Captain; approved by Caleb |
| 19 | Feature PRs don't edit the implementation plan; see [AGENTS.md](../AGENTS.md) | Captain; approved by Caleb |
| 43 | Phalanx always delivers the PR; each item's target chooses whether it merges | Caleb |
| 44 | Google sign-in serves browser users only; Captains, writers, reconciler and CLI keep bearer tokens; see [Google sign-in](google-sign-in.md) | Captain |
| 47 | Architect Phalanx for many users, not only Caleb | Caleb |
| 48 | A workspace is the tenancy boundary with owner, member and viewer roles; Git credentials stay off the server | Captain |
| 49 | [DASHBOARD.md](../DASHBOARD.md) is the accepted dashboard design | Caleb |
| 51 | Finish, validate and polish v1 before multi-user or dashboard work; [ROADMAP.md](../ROADMAP.md) orders the stages | Caleb |
| 53 | v1 is polished when the live backlog run and clean acceptance batch pass with `main` CI green; fix only blocking findings first | Caleb |
| 57 | Build and accept the first dashboard phase on the local server before adding hosted sign-in | Caleb |
| 59 | The opt-in local board allows tokenless loopback reads and same-origin actions; see [configuration](configuration.md#environment-variables) | Caleb |
| 63 | Keep working until you really can't: one registered writer carries an item across runnable stages | Caleb |
| 67 | No migrations or backwards-compatibility machinery unless requested; never delete live data; see [AGENTS.md](../AGENTS.md) | Caleb |
| 68 | Phalanx adds visibility and coordination, never an extra permission gate; repository rules, trust and credentials stay the gates | Caleb |
| 69 | The Phalanx server and GitHub are the source of truth, GitHub winning on PR facts; no client-local state database | Caleb |
| 70 | Several Captains may run; they only coordinate, each execution has one writer, and Captains rotate through successors | Caleb |
| 71 | The [direct-session defaults](direct-sessions.md#decisions) apply as amended by 89, 92 and 93 | Caleb |
| 74 | The GitHub reconciler only observes and raises flags; trusted local checks never gate work | Captain |
| 75 | `phx shift` is the Captain client; the charter is TOML kept outside any checkout and revisioned by SHA-256 | Captain |
| 77 | Worker sessions open in one trusted runtime workspace for the direct worktrees folder | Caleb |
| 78 | Captain state only moves forward (active, ending, ended); successors are named after their parent | Captain |
| 79 | The server, not the Captain, classifies reported `phx ` sessions as orphaned or duplicate writers | Captain |
| 81 | Writer PRs run development, self-review, publication and delivery; only the primary PR advances them | Captain |
| 83 | Any live Captain tends every confirmed writer and quotes worker instructions verbatim, never paraphrasing | Captain |
| 84 | Onboarding verifies repository setup but never guesses local checks or grants trust | Captain |
| 85 | PR intake defaults to `checked_in`; open PR items can be steered between ready and merge targets | Captain |
| 86 | The reconciler records owner merges of completed ready PRs, releasing dependencies without reopening work | Captain |
| 89 | Dispatch `max_writers` is the only workspace writer limit, owner-editable; charters cannot set one | Owner |
| 92 | Captains rotate after 24 elapsed hours and reinforce charter and workflow every 90 minutes | Caleb |
| 93 | Publication may precede merge gates; see the [merge decision](writer-operations.md#merge-decision-before-auto-merge) | Work-item requirement |
| 94 | Any qualified independent reviewer may approve; see the [worker prompt](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery) | Work-item requirement; Captain |
| 95 | On Windows the API raises only its own inherited Idle or BelowNormal priority to Normal | Captain |
| 96 | API outages don't gate authorized writer work; see [control-plane outages](writer-operations.md#control-plane-outages) | Caleb |
| 97 | API outages never replace Captains; see the [Captain prompt](../phalanx/prompts/captain.md#shared-apicontrol-plane-outages) | Caleb |
| 98 | Go is the only HTTP server runtime; see the [server guide](../server/README.md) | Work-item requirement |
| 99 | SQLite stays the local default; production runs on Cloud Run with Cloud SQL PostgreSQL 17; see [storage](configuration.md#local-storage-modes) | Caleb |
| 100 | Measured progress on numeric targets that keeps safeguards is delivered; see the [worker prompt](../phalanx/prompts/worker.md#bounded-optimization-and-decisions) | Caleb |
| 101 | Idle Captain wakes back off 5, 10, 30, 60 then 120 minutes; see the [Captain prompt](../phalanx/prompts/captain.md#authority-and-shift-lifetime) | Caleb |
| 102 | Every `main` push deploys to Cloud Run after CI; see [deployment](deployment.md#automatic-cloud-run-deployment) | Caleb |
| 103 | The live Captain may file work through owner-authenticated intake; see the [intake prompt](../phalanx/prompts/intake.md) | Caleb |
| 104 | Go rejects malformed HTTP requests before routing with no durable effects; see [HTTP transport compatibility](../server/README.md#http-transport-compatibility) | Caleb |
| 105 | Superseded by 106 | Caleb |
| 106 | Phone dispatch uses a ChatGPT custom MCP plugin whose Google access token grants only the intake role; see [ChatGPT dispatch](chatgpt-dispatch.md) | Caleb |
| 107 | Only owners can pause new pickup and registration for a Captain runtime and optional account without interrupting running writers; see [scoped pauses](work-items.md#pause-dispatch-by-provider) | Captain; owner requested scoped pauses |
| 108 | Captains report [provider exhaustion](work-items.md#report-provider-exhaustion) for stopped writers to requeue without a retry and pause scoped dispatch | Writer; owner requested exhaustion requeue |
| 109 | Record provider quota only from verified sources and let an opt-in owner threshold manage only quota-owned scoped pauses; see [provider quota monitoring](work-items.md#provider-quota-monitoring) | Captain; owner requested quota monitoring |
| 110 | [Additive migrations](../server/internal/postgres/README.md#additive-migrations) must keep the serving build healthy and preserve runtime grants | Owner |
| 111 | Superseded by 112 | Writer; owner requested guardrails |
| 112 | Captains use a larger context window when the runtime offers one and follow only the short checkpoint rule in `shift prompt context`; no fixed token targets or canary | Caleb |
| 115 | No repeat-confirmation prompts; Captains admit owner-requested work through the intake API and keep authorized work moving while an unverified request waits | Caleb |
| 116 | A session stalled on a model routing or selection error switches to the charter's fallback model, or a comparable available one, and resumes | Caleb |
| 117 | Archive verified-obsolete Phalanx sessions without asking, including finished sessions of ended predecessor Captains when the runtime allows | Caleb |
| 118 | Verified owner decisions settle choices without reconfirmation or waiving gates; see [writer task context](../phalanx/prompts/worker.md#task-context) | Captain; owner requested fewer blockers |
| 120 | A primary PR closed without merge is reopened through a Captain reply unless a person closed it deliberately | Captain; owner requested fewer blockers |
| 121 | The Captain wake automatically refreshes [managed checks environments](npm-provisioning.md#prepared-checks-refresh) from the base lockfile; writers keep working and rely on CI meanwhile | Captain; owner requested fewer blockers |
| 122 | Captains answer routine questions at once and notify the owner on the first wake for decisions that need them; no per-batch item cap | Captain; owner requested fewer blockers |
| 123 | Scribe shows each Captain's runtime and short hostname, and uses the open writer's recorded Captain binding for item attribution | Captain; owner requested multi-Captain visibility |
| 124 | Publish [attributed usage](usage.md#closed-executions) for completed work with one exclusive writer session | Captain; Caleb requested per-session usage |
| 125 | Design for forward progress; see [AGENTS.md](../AGENTS.md#design-priorities) | Caleb |
| 126 | [Repository onboarding](install.md#onboard-a-repository-in-one-step) verifies GitHub.com's automatic head-branch deletion and reports how a repository admin can enable it if disabled. Registration alone does not check or change the setting. | Captain; Caleb asked to resolve stale merged branches |
| 127 | Blocking owner questions go to [child sessions](../phalanx/prompts/captain.md#owner-decisions); the Captain keeps coordinating | Owner |
| 128 | Writers select their [independent reviewer](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery); this never replaces GitHub-required review | Captain; recurring reviewer-routing blocker |
| 129 | Captains launch writers with `shift launch`'s short `launch_prompt`; the writer prints the staged canonical kickoff with `work kickoff --sha256` (digest and nonce verified). Admitted PR targets authorize the PR, and `checked_in` its merge, without repeat owner approval. `shift wake` lists `launch_stalls` for items eligible across two wakes with free capacity | Owner (item 54290ada; "Figure it out. We need to continue execution.") |
| 130 | [Readable branches](direct-sessions.md#github-reconciliation) are always generated for new PR items; existing branch names stay unchanged | Owner (item d27713c9) |
| 131 | Owners and acting Captains [record work merged outside Phalanx](work-items.md#record-work-merged-outside-phalanx) as `checked_in` after verifying the merged PR on GitHub, and repair an execution cancelled as obsolete the same way, so dependents release | Owner (item 86ad490d) |
| 132 | The owner may transfer coordination from an exact unavailable Captain to an exact live Captain across runtimes. Writer replacement and machine recovery are separate operations. Superseded by 138 | Owner (item c9f8c81d) |
| 133 | A sandboxed writer without GitHub access records a request and the host publishes only its reviewed head and prepared branch, without merging; see [sandboxed publication](sandboxed-publication.md). `shift launch` refuses a PR writer when host access is missing | Writer; Captain-admitted blocker (item c8d42c05) |
| 134 | A Claude Code keeper replaces or resumes a Captain only on proof that its client process stopped, and an ending Claude Code Captain stays on shift until its successor records two wakes; see [Claude Code](claude-code.md#keep-it-running) | Writer (item 2e25649a) |
| 135 | Target-branch movement alone never requires a refresh, repeat CI, renewed review or merge window; post-merge CI is the safety net. Supersedes the integration-base rule added in PR 745; see [target branch advances](writer-operations.md#target-branch-advances) | Caleb |
| 136 | [Codex launch](codex-launch.md) uses the private Unix WebSocket by default and reports bounded runtime readiness per Captain. Recover a confirmed writer in its existing thread after native readiness returns. | Writer implementing the owner's durable launch and readiness request |
| 137 | The [Windows reconciler launcher](self-host.md#windows-reconciler-restart) owns worker and check processes in a Windows job. Restart verification uses the old process handle, the state lock and a fresh pass receipt from the intended client. | Writer (item 95600251) |
| 138 | The owner may [hand items or a whole shift](direct-sessions.md#hand-work-to-another-captain) to any live Captain, even from a live one, as a recorded owner action that agents cannot grant themselves. An inherited writer stays until its stop is recorded | Owner (item 08871704); the writer chose the stop rule and the single endpoint |
