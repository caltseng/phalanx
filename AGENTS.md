# Phalanx repository instructions

## Start here

- Before starting a task, check for a matching skill in `.agents/skills/<name>/SKILL.md` and follow it; if your runtime does not discover repo skills automatically, read the matching file directly.
- Read [README.md](README.md) for the project goal and [SPEC.md](SPEC.md) for the current design. Treat options in the design questions as proposals. Record each decision as it is made in its own new file under `docs/decisions/`, following [docs/decisions.md](docs/decisions.md); never add a numbered row.
- Implement against the current Markdown spec in small, independently reviewable PRs. Track remaining work in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).
- Feature PRs don't edit IMPLEMENTATION_PLAN.md. The Captain or plan session batches status and ordering updates after merges.
- Branch new work from `main`. Stack only when the code truly depends on an unmerged PR.
- The Captain resolves routine design questions and logs decisions and their actual authors in the [decision log](docs/decisions.md) for owner review. To change an explicit owner decision or obtain missing authority, follow [Owner decisions](phalanx/prompts/captain.md#owner-decisions).

## Design priorities

- **Forward progress first.** Favor completion: prefer safe defaults, automation and scoped standing permissions over new gates, confirmations, waits or manual steps. Preserve trust, credential, privacy, authorization, CI, review, charter and fencing safeguards; never bypass protections as admin.
- **Prefer simplicity.** Choose the smallest design that keeps state correct and resumable. Add abstractions, services or settings only for concrete needs, and scope constraints to the operations that need them. Change schemas, APIs or formats with their callers instead of adding migrations or compatibility machinery unless the owner asks. This doesn't authorize deleting or resetting live data.
- Keep Phalanx usable by others, not coupled to any individual's identity. Use roles in operating instructions and operator-configured identities, credentials, paths and repository mappings rather than personal defaults. Preserve identity verification, authorization, privacy and ownership checks, including the configured issue-scout author identity. Historical attribution and canonical project URLs are not personal configuration.
- Put each operating policy in one canonical prompt and link to it instead of copying it. Follow the [Captain workflow](phalanx/prompts/captain.md#keep-work-moving) and [writer/delivery policy](phalanx/prompts/worker.md).
- Deployment authority and live-adoption evidence follow [the deployment guide](docs/deployment.md#standing-authority-for-compatible-upgrades).

## Architecture

- Run one standalone HTTP API server: production is Cloud Run with Cloud SQL PostgreSQL, and local servers default to SQLite. Captain, writer, reconciler and CLI clients use a configurable base URL and credentials and reach queue storage only through the API.
- Keep queue state, attempts, work history and reports behind the API. Keep checkout mappings and Git credentials local. Captains register native writers; each writer uses its scoped credential from the item's Git directory, never the Captain's runner token.
- Stay runtime-neutral. Design the shared contracts for agent runtimes that can run visible worker sessions; see the [README runtime table](README.md#how-it-works) for current integration status. Don't encode a preferred runtime, or one runtime's tools, names or behavior, in the core, specs, plan, branch names or tests. Captains use their runtime's native session tools and the shared writer registration and result contracts. Preserve enough handoff context to resume with a fresh agent after a reply or interruption.
- Stay platform-neutral on the client side. The CLI, Captain sessions, reconciler and local checks must work on Windows, macOS, and Linux. Use portable paths, processes, signals, file locking and shells, and keep OS-specific behavior behind small, tested branches. CI must cover each supported OS. The server only needs to run where it is hosted.
- Build for many users, alone or in teams, in workspaces on a shared server ([SPEC.md](SPEC.md#users-and-workspaces)). Don't assume a single owner in the API, data model, dashboard or copy:
  - Scope new server state to a workspace.
  - Attribute requests and actions to a user or runner identity.
  - Keep each user's Git credentials on their own runner.

  Ship the single-workspace path first, and add multi-user features in their own plan rows.
- Allow independent work to run in parallel, including within one repo. Use atomic per-item claims and isolated worktrees for PR tasks. Design and test for large queues and many concurrent workers on one machine; multi-device execution and handoff are P2.
- Reuse the item’s worktree across stages on the same machine. Support interdependent work in v1, with explicit upstream milestones and parallel execution when dependencies allow. Campaign grouping, task decomposition, and automatic replanning can come later.
- Make max concurrency and dispatch pause configurable. Rank eligible pickup by intake priority, oldest execution first within each priority.
- Keep lifecycle transitions explicit and server-owned. Active waits and failures need visible reasons and recovery paths. Closed executions have one [final output](STATE_MACHINE.md#final-output-guard). Bind validation and review evidence to the revision checked.
- **D1:** writers own development, self-review, publication and delivery fixes. The reconciler observes one primary PR. **D3:** trusted local checks run serially in reconciler scratch worktrees and raise flags, not a Phalanx gate.
- Define transitions in the authoritative Markdown specs, with the detailed rules in [STATE_MACHINE.md](STATE_MACHINE.md). Update its Mermaid diagrams when transitions change.
- For architecture changes, trace the implementation and keep [the implementation map](docs/architecture.md), active operating guides and diagrams consistent. Label historical evidence and undeployed proposals explicitly rather than turning either into current guidance.

## Working in repositories

- Verify the checkout and its working-tree state before editing. Preserve existing changes. For work dispatched to another repo, follow that repo’s applicable instructions and keep the work scoped to the item.
- Use `phalanx/` for new topic branches unless the owner or the target repo specifies otherwise.
- As a best effort, select validation based on what the diff touches and report any gaps. Don't
  duplicate coverage from a required check on the same head or rerun a passing check on that head
  without recording a concrete reason. Never skip repository-required gates, including the local
  checks below. See the [writer work loop](phalanx/prompts/worker.md#work-loop).
- CI runs `ruff check` for unused Python imports, local assignments and loop variables only.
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
