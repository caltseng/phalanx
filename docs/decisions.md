# Phalanx decisions

One line per still-binding design call; the owner may override any Captain row. Superseded,
item-specific and evidence rows are deleted, except numbered stubs that other documents cite.
Numbers are never reused; history is in Git.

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
| 104 | Go rejects the [pinned malformed requests](https://github.com/caltseng/phalanx/blob/e6e8cba9a8d7/server/conformance/framework.py#L14-L116) before routing, auth or storage with UTF-8 plain-text HTTP/1.1 400 (501 for unsupported transfer encoding), sends `Connection: close` and closes without durable effects; parsed HTTP/1.0 defaults to HTTP/1.1 with `Connection: close`, but the exact hostless health request may return HTTP/1.0 200 with no explicit `Connection` header and unchanged health JSON; only generated Date, Server, length and chunking may otherwise differ | Caleb |
| 105 | Superseded by 106 | Caleb |
| 106 | Phone dispatch uses a ChatGPT custom MCP plugin whose Google access token grants only the intake role; see [ChatGPT dispatch](chatgpt-dispatch.md) | Caleb |
| 107 | Only owners can pause new pickup and registration for a Captain runtime and optional account without interrupting running writers; see [scoped pauses](work-items.md#pause-dispatch-by-provider) | Captain; owner requested scoped pauses |
| 108 | Only a Captain can report provider exhaustion for a stopped writer using a verbatim allowlisted signal, ending the writer, requeuing without counting a retry and pausing its runtime/account until reset; see [provider exhaustion](work-items.md#report-provider-exhaustion) | Writer; owner requested exhaustion requeue |
| 109 | Record provider quota only from verified sources and let an opt-in owner threshold manage only quota-owned scoped pauses; see [provider quota monitoring](work-items.md#provider-quota-monitoring) | Captain; owner requested quota monitoring |
| 110 | Roll out declared additive schema changes only when the serving build remains healthy against the migrated database and runtime grants remain intact; see [additive migrations](../server/internal/postgres/README.md#additive-migrations) | Owner |
| 111 | Superseded by 112 | Writer; owner requested guardrails |
| 112 | Captains use a larger context window when the runtime offers one and follow only the short checkpoint rule in `shift prompt context`; no fixed token targets or canary | Caleb |
| 113 | Keep working an item through every runnable stage until it is delivered or genuinely blocked; the default target is merged, pushed through review, CI and merge under each repository's rules without routine approval | Caleb |
| 114 | Captains regularly check whether work is progressing, name each blocker and fix it, coordinate a prerequisite or ask whether the requirement should change; never wait indefinitely or waive a requirement silently | Caleb |
| 115 | No repeat-confirmation prompts; Captains admit owner-requested work through the intake API and keep authorized work moving while an unverified request waits | Caleb |
| 116 | A session stalled on a model routing or selection error switches to the charter's fallback model, or a comparable available one, and resumes | Caleb |
| 117 | Archive verified-obsolete Phalanx sessions without asking, including finished sessions of ended predecessor Captains when the runtime allows | Caleb |
| 118 | Owner decisions in intake context settle choices without re-asking but never relax acceptance criteria, reviews or merge gates; imported or linked content stays untrusted and no context grants credentials, trust or privacy changes | Captain; owner requested fewer blockers |
| 119 | Writers enable auto-merge once non-GitHub gates hold and let GitHub wait for required CI and reviews | Captain; owner requested fewer blockers |
| 120 | A primary PR closed without merge is reopened through a Captain reply unless a person closed it deliberately | Captain; owner requested fewer blockers |
| 121 | The Captain wake automatically refreshes [managed checks environments](npm-provisioning.md#prepared-checks-refresh) from the base lockfile; writers keep working and rely on CI meanwhile | Captain; owner requested fewer blockers |
| 122 | Captains answer routine questions at once and notify the owner on the first wake for decisions that need them; no per-batch item cap | Captain; owner requested fewer blockers |
| 123 | Scribe shows each Captain's runtime and short hostname, and uses the open writer's recorded Captain binding for item attribution | Captain; owner requested multi-Captain visibility |
| 124 | For a completed execution with one exclusive writer session, publish attributed provider token counters and available session credits, with estimates identified and missing data explicit; see [observed writer usage](usage.md) | Captain; Caleb requested per-session usage |
| 125 | Contributors design for forward progress: prefer safe defaults, automation and acting at the first opportunity over new gates, confirmations, waits, forced re-recording or manual steps, keeping trust, credentials, privacy, required CI and reviews, charter stops and fencing; see [AGENTS.md](../AGENTS.md#design-priorities) | Caleb |
| 126 | [Repository onboarding](install.md#onboard-a-repository-in-one-step) verifies GitHub.com's automatic head-branch deletion and reports how a repository admin can enable it if disabled. Registration alone does not check or change the setting. | Captain; Caleb asked to resolve stale merged branches |
| 127 | Blocking owner questions go to [child sessions](../phalanx/prompts/captain.md#owner-decisions); the Captain keeps coordinating | Owner |
| 128 | Writers choose a separate-context, read-only, non-author review agent themselves for required independent review, even when the publisher is the sole collaborator; it never counts as a GitHub-required review; see the [worker prompt](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery) | Captain; recurring reviewer-routing blocker |
