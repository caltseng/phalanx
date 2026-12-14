# Phalanx repository instructions

## Start here

- Read [README.md](README.md) for the project goal and [SPEC.md](SPEC.md) for the current design. Treat options in the design questions as proposals. Record decisions in [docs/decisions.md](docs/decisions.md) as they are made.
- Implement against the current Markdown spec in small, independently reviewable PRs. Track remaining work in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).
- Feature PRs don't edit IMPLEMENTATION_PLAN.md. The Captain or plan session batches status and ordering updates after merges.
- Branch new work from `main`. Stack only when the code truly depends on an unmerged PR.
- The Captain answers owner and design questions on Phalanx development with a best guess and logs each in [docs/decisions.md](docs/decisions.md) for the repository owner's review. Record who decided each row, and don't change an explicit owner decision without asking the owner. Ask the owner only for missing authority or credentials.

## Design priorities

- **Forward progress first.** Reduce barriers and blockers, and push every item to completion. When designing a feature, prompt or process, prefer a safe default, automation or acting at the first opportunity over a new gate, confirmation, wait, expiry that forces redoing work, or manual step. Keep the real safeguards: trust, credentials, privacy, authorization, required CI and reviews, charter stops, fencing and no admin bypass. Ask the owner only when human judgment materially affects the outcome or authority is missing, and propose a default.
- Default to self-resolution. Run checks, diagnose failures, retry transient errors, fix routine conflicts and address actionable review feedback. Keep working until an item is delivered or genuinely blocked. Then name the blocker and its recovery path, try a different scoped recovery when it can help, and keep unrelated eligible work moving within capacity.
- Set up standing permissions and credentials for routine, in-scope operations so they run without interactive prompts. Respect repository rules and external approval gates, and surface missing access as an actionable blocker.
- Prioritize reliable delivery and simplicity. Choose the smallest design that keeps state correct and lets interrupted work resume. Design and test for a large queue and many concurrent workers on one machine. Multi-device execution and handoff are P2.
- Prioritize simplicity. Don't add database migrations, legacy-schema support or backwards-compatibility machinery unless the owner asks for it: change the schema, API or format directly and update its callers. This doesn't permit deleting or resetting live data, and checks, trust and authorization still apply.
- Keep Phalanx usable by others, not coupled to any individual's identity. Use roles in operating instructions and operator-configured identities, credentials, paths and repository mappings rather than personal defaults. Preserve identity verification, authorization, privacy and ownership checks, including the configured issue-scout author identity. Historical attribution and canonical project URLs are not personal configuration.
- Add abstractions, services and settings only when they solve a concrete problem. Scope each constraint to the operation that needs it, and leave teams and runtimes room to work within their own repo’s requirements.
- Follow the canonical [writer/delivery policy](phalanx/prompts/worker.md) and [Captain workflow](phalanx/prompts/captain.md), including their referenced protocols.
- Put each new operating policy in exactly one canonical prompt; link from other guidance instead of copying it.
- Deployment authority and live-adoption evidence follow [the deployment guide](docs/deployment.md#standing-authority-for-compatible-upgrades).
- Never fail silently. Give every wait or failure a visible reason and a recovery path. Notify the owner when a blocker needs their attention. Every closed execution records one final output under the [final output guard](STATE_MACHINE.md#final-output-guard).
- Two PRs are better than zero. Reuse a matching PR when found. After a bounded search, retry uncertain PR creation rather than lose delivery. Record one primary PR and surface any duplicates. Reconcile an uncertain merge before retrying and check in only the verified primary PR.

## Architecture

- Run one standalone HTTP API server: production is Cloud Run with Cloud SQL PostgreSQL, and local servers default to SQLite. Captain, writer, reconciler and CLI clients use a configurable base URL and credentials and reach queue storage only through the API.
- Keep queue state, attempts, work history and reports behind the API. Keep checkout mappings and Git credentials local. Captains register native writers; each writer uses its scoped credential from the item's Git directory, never the Captain's runner token.
- Stay runtime-neutral. Phalanx must work with any agent runtime that can run visible worker sessions, such as Codex, GitHub Copilot CLI or the GitHub Copilot app, and Claude Code. Don't encode a preferred runtime, or one runtime's tools, names or behavior, in the core, specs, plan, branch names or tests. Captains use their runtime's native session tools and the shared writer registration and result contracts. Preserve enough handoff context to resume with a fresh agent after a reply or interruption.
- Stay platform-neutral on the client side. The CLI, Captain sessions, reconciler and local checks must work on Windows, macOS, and Linux. Use portable paths, processes, signals, file locking and shells, and keep OS-specific behavior behind small, tested branches. CI must cover each supported OS. The server only needs to run where it is hosted.
- Build for many users, alone or in teams, in workspaces on a shared server ([SPEC.md](SPEC.md#users-and-workspaces)). Don't assume a single owner in the API, data model, dashboard or copy:
  - Scope new server state to a workspace.
  - Attribute requests and actions to a user or runner identity.
  - Keep each user's Git credentials on their own runner.

  Ship the single-workspace path first, and add multi-user features in their own plan rows.
- Allow independent work to run in parallel, including within one repo. Use atomic per-item claims and isolated worktrees for PR tasks. Check for previously created outputs before retrying publication.
- Reuse the item’s worktree across stages on the same machine. Support interdependent work in v1, with explicit upstream milestones and parallel execution when dependencies allow. Campaign grouping, task decomposition, and automatic replanning can come later.
- Make max concurrency and dispatch pause configurable. Rank eligible pickup by intake priority, oldest execution first within each priority. Keep the wait reason visible when an item cannot run.
- Keep lifecycle transitions explicit and server-owned. Every active state needs a next action, a resume trigger, or a clear recovery path. Bind validation and review evidence to the revision checked, and reconcile GitHub state before retrying publication or check-in.
- **D1:** writers own development, self-review, publication and delivery fixes; no separate PR-stage executor or client SQLite journal exists. The reconciler observes one primary PR. Apply the [canonical work loop and merge policy](phalanx/prompts/worker.md). **D3:** trusted local checks run serially in reconciler scratch worktrees and raise flags, not a Phalanx gate.
- Define transitions in the authoritative Markdown specs, with the detailed rules in [STATE_MACHINE.md](STATE_MACHINE.md). Update its Mermaid diagrams when transitions change.
- For architecture changes, trace the implementation and keep [the implementation map](docs/architecture.md), active operating guides and diagrams consistent. The API/Scribe server remains; the relay, Captain CLI loop, numbered slots and client journals are retired. Label historical evidence and undeployed proposals explicitly rather than turning either into current guidance.

## Working in repositories

- Verify the checkout and its working-tree state before editing. Preserve existing changes. For work dispatched to another repo, follow that repo’s applicable instructions and keep the work scoped to the item.
- Use `phalanx/` for new topic branches unless the owner or the target repo specifies otherwise. Run checks appropriate to the change and report any gaps.
- Before you open or update a Phalanx PR, run only the tests that cover the change, one module at a time with `python -m unittest discover -s tests -p test_x.py`. The full suite runs in GitHub CI and gates the merge. Run:
  - every changed test module;
  - every test module that imports a changed `phalanx/` module;
  - for native server-side changes under `server/internal/` or `server/cmd/`, or shared fixture changes, also the modules that start the real Go server and drive affected routes. Python server-domain modules and their unit tests are retired; seed through Go HTTP or plain SQL.
  - Some changes always need their safety tests as well:
    - store, claims, leases, fencing or dispatch: `test_dispatch`, `test_writers`, `test_writer_delivery` and `test_bootstrap`
    - Captain sessions or recovery: `test_shift`, `test_charter`, `test_shift_archive`, `test_writers`, `test_writer_delivery` and `test_reconciler`
    - workspaces, Git publication or check-in: `test_workspaces`, `test_writers`, `test_writer_delivery` and `test_reconciler`
- For Phalanx work items, record the report or PR and its verification. Check in only when authorized by the work item or repository policy and after the current PR head satisfies the required checks and approvals.
- End PR descriptions that Phalanx creates with `Spearheaded by [Phalanx](https://github.com/caltseng/phalanx)`. Preserve the footer across updates and retries.
