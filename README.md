# Phalanx

<img src="phalanx/static/phalanx-brand.svg" alt="Phalanx — Push forward: ivory chevron on a crimson circular shield with a gold rim" width="296" height="76">

**Delegate outcomes, not repeated prompts.** Phalanx keeps a queue of agent work moving
across repositories, from clear acceptance criteria through implementation, review, checks
and a merged pull request or stored Markdown report. Durable ownership preserves work
when a chat ends, a Captain changes, CI fails or a decision blocks progress; the board
shows what's moving, what's blocked and what needs you.

**[Visit the live site](https://phalanx-nnv3l3xjoa-ue.a.run.app/)** ·
[Sign in to the Scribe dashboard](https://phalanx-nnv3l3xjoa-ue.a.run.app/operator/) ·
[API reference](https://phalanx-nnv3l3xjoa-ue.a.run.app/docs) ·
[Run your own](#quickstart-local-source-preview)

<a href="https://phalanx-nnv3l3xjoa-ue.a.run.app/"><img src="phalanx/static/landing/og.png" alt="Phalanx: intake, Captain, isolated writers, review and CI flowing to a merged pull request." width="720"></a>

The live site is the maintainer's hosted instance; its dashboard sign-in is for that
instance's configured users. To use Phalanx with your own repositories, run your own server.

For one small change, a normal coding chat is simpler. Use Phalanx when coordinating
several workstreams costs more than writing the code.

- **1 writer** per item, in its own worktree.
- **Exact-head** self-review, CI and optional independent review.
- **Verified** merge or stored report, every time.
- **Any runtime** with visible agent sessions.

## See it run

Short clips recorded from the real Scribe dashboard code, driven by fictional demo
data: no real repositories, people or credentials. Select a still to play its clip
on the live site.

<a href="https://phalanx-nnv3l3xjoa-ue.a.run.app/operator/assets/landing/flow.mp4"><img src="phalanx/static/landing/flow.webp" alt="Scribe dashboard: three writers move work items through self-review and publication in parallel" width="640"></a>

**Parallel delivery.** Four items arrive; three writers start in parallel within capacity,
move through self-review and publication, and the first PR merges.

<a href="https://phalanx-nnv3l3xjoa-ue.a.run.app/operator/assets/landing/question.mp4"><img src="phalanx/static/landing/question.webp" alt="Scribe dashboard: a writer's question with options and a proposed default under Needs you" width="640"></a>

**Needs you.** A writer asks instead of guessing: the question, options and a proposed
default appear under Needs you, and the same writer resumes after your reply.

<a href="https://phalanx-nnv3l3xjoa-ue.a.run.app/operator/assets/landing/delivery.mp4"><img src="phalanx/static/landing/delivery.webp" alt="Scribe dashboard timeline: CI on the exact head and an independent approval before the recorded merge" width="640"></a>

**Evidence-backed merges.** In this example repository, which requires independent review,
the timeline shows CI on the exact head and an independent approval before the merge is recorded.

## How it works

You describe the outcome. A Captain coordinates; writers do the work in parallel;
gates decide when it ships. Every step is durable, visible and resumable.


1. File a work item for a registered repository with a goal, context and acceptance criteria.
2. Start a **muster**: a Captain selects eligible work under an operator-owned charter
   and launches visible writers in parallel, each with an isolated item worktree.
3. Writers implement, check, self-review and publish. A reconciler follows GitHub,
   flags actionable problems and supplies evidence for verified delivery.

Ordinary authorized API and Scribe intake in a charter repository enters Captain pickup
without listing every item in charter notes. Notes may order or constrain work; excluded
items show a concrete pickup reason in Captain status and Scribe.

Phalanx is runtime-neutral: Codex, GitHub Copilot CLI or app, Claude Code, and other
runtimes with visible sessions can follow the [direct-session contract](docs/direct-sessions.md).
The CLI, Captain/writer clients and reconciler support Windows, macOS and Linux.
Each operator supplies their own identities, credentials, paths and repository mappings;
configured identity verification and ownership checks still apply.

### In your agent app

Phalanx works **inside your agent tooling**, not as a separate headless agent service.
For example, in the GitHub Copilot or Codex apps, the Captain chat and its delegated
writer sessions are native sessions in the app. You can switch to them, see their work
and steer them when necessary, just as you would a coding chat you started yourself.
Captain coordination and delegation use the runtime's native session tools, keeping
the app's conversation, visibility and steering experience rather than replacing it.

Scribe complements these chats with a durable work board; it does not replace the
agent app. The backend tracks work across sessions, while the sessions themselves
run in your configured runtime on an execution host with the required checkouts.

## Autonomy with the safety rails on

| Feature | What it means |
| --- | --- |
| **Safety gates** | Merges need green required checks, resolved feedback and your repository's protections on the exact final head. Draft and ready-only ceilings are never promoted. |
| **Independent review** | Self-review is bound to the candidate commit. When your repository or charter requires it, a reviewer independent of the author approves the final head, and new commits need fresh approval. |
| **Deterministic deploys** | An optional pipeline deploys CI-green main commits one at a time: pinned image digest, database backup, tagged health checks, then traffic, with automatic rollback. |
| **Scheduling and backoff** | Priority and age order pickup. Building and Total limits share capacity across Captains and repositories; retries back off and every wait shows its resume trigger. |
| **Many repositories, one board** | Run independent work in parallel across repositories, even within one, with isolated worktrees, explicit dependencies and per-repository rules. |
| **Questions, not guesses** | When judgment matters, writers ask with concrete options and a proposed default. Your reply resumes the same writer with its context intact. |
| **Durable and resumable** | Work state lives behind the API, not in a chat. When a session ends, a Captain changes or CI fails, work resumes from recorded evidence. |

## Architecture and lifecycle

| Component | Responsibility |
| --- | --- |
| **Backend: Go HTTP API with SQLite or PostgreSQL 17** | Authenticated persistence for work state, fenced attempts, history and outputs; queue mutations stay server-owned. Runs on the operator machine; the maintainer's instance is operator-hosted on Google Cloud Run + Cloud SQL ([storage and deployment modes](#storage-and-deployment-modes)). |
| **Scribe dashboard** | Browser work board at `/operator/`: create work, follow timelines, answer questions and inspect flags and dispatch settings. Its **Endpoint** indicator shows the API origin in use, labelled Local or Cloud ([Home](DASHBOARD.md#home)). |
| **Local Captain chat** | Native session in your agent runtime that reads the charter and runtime inventory, prepares worktrees, registers writers and coordinates recovery. |
| **Writer sessions** | Visible, steerable native sessions that implement, check, self-review, publish and fix their primary PR through delivery. |
| **Execution host** | Holds local checkouts, isolated item worktrees, prepared checks environments and private Git and scoped writer credentials. |
| **GitHub reconciler** | Independently observes GitHub and runs trusted local checks; the API derives flags and verifies delivery. |
| **Runtime keeper** | Uses native schedules and session tools to start a Captain when needed, preserving existing writers. |

Clients reach work state through the API. The execution host keeps worktrees, prepared
checks environments and private credentials; each writer has its own scoped credential.
Operator-owned Building and Total limits apply across Captains and repositories, with
waiting writers retaining Total. See [configuration](docs/configuration.md) for capacity
settings and [architecture](docs/architecture.md) for code ownership, diagrams and recovery
boundaries.

### Storage and deployment modes

The same Go server, state machine and HTTP clients serve every mode; only the
storage selection and where the API runs differ.

| Mode | Storage selection | Where it runs |
| --- | --- | --- |
| **Local SQLite (default)** | `PHALANX_STORAGE` unset or `sqlite`, with an initialized `PHALANX_DB` file. | Loopback Go server on the operator machine: the [quickstart](#quickstart-local-source-preview), [install](docs/install.md) and [deployment tooling](docs/deployment.md). |
| **Local PostgreSQL 17** | `PHALANX_STORAGE=postgres` and a private `PHALANX_POSTGRES_DSN`, with `PHALANX_DB` unset. | Loopback Go server, `deploy run server` or the [Windows supervisor](docs/windows-api-supervisor.md); see the [local PostgreSQL alternative](#local-postgresql-alternative). |
| **Hosted (operator-managed)** | PostgreSQL 17 on Google Cloud SQL. | The Go server in container listen mode on Google Cloud Run, over HTTPS with Phalanx bearer-token auth. |

The maintainer's production API currently runs in the hosted mode. Only the API, Scribe
and database move: Captains, writers, the reconciler and the CLI stay on the operator's
execution host with its checkouts and Git credentials, and reach the API at its HTTPS URL
(`PHALANX_API_URL` in the private environment file or `--api-url`) with their existing
owner, runner or scoped writer bearer tokens. Keep the URL, tokens and connection
settings in private configuration. Main commits roll out to Cloud Run through the
[deploy workflow](docs/deployment.md#automatic-cloud-run-deployment) once an operator
configures it. This repository does not automate Cloud Run/Cloud SQL provisioning (IAM,
secrets, networking); the one-time operator setup is the
[first-time Cloud Run bootstrap](docs/cloud-run-bootstrap.md), and
the supported setup path remains the local server. See the
[container hosting boundary](server/containers/README.md#hosting-boundary)
for instance and connection-budget requirements, and roadmap stage 3, Hosted for one user,
in the [roadmap](ROADMAP.md) for Google sign-in and multi-device work.

Selecting a backend never converts data. Back up and restore SQLite with
[SQLite recovery](docs/recovery.md#back-up-and-restore-sqlite); import an existing
SQLite store into a new PostgreSQL database offline, and back up or restore PostgreSQL,
with [PostgreSQL recovery](docs/recovery.md#local-postgresql-offline-recovery).

PR work follows `development -> self_review -> publication -> delivery`, with review
bound to the candidate commit. Publication records one primary PR; it is not completion.
The same writer stays registered during delivery waits and fixes actionable problems.

| Target or mode | Verified output |
| --- | --- |
| **`checked_in` (default)** | A merge into the target branch, observed by the reconciler. |
| **`ready_for_check_in`** | A ready PR on the target base with required checks satisfied, feedback addressed and conflicts resolved; the owner controls merging. |
| **Draft publication** | An open draft at the self-reviewed candidate and target base; `--publication-mode draft` preserves this ceiling for either PR target. |
| **`report`** | A durably stored Markdown field report after `report_drafting -> report_review -> report_storage`. |

GitHub's required checks, reviews and merge rules apply. Before merging or enabling
auto-merge, writers satisfy the [merge decision gates](docs/writer-operations.md#merge-decision-before-auto-merge).
Publication may proceed with auto-merge off while gates remain outstanding. Questions,
dependencies and retries preserve context; failure and cancellation reports retain partial
results and recovery information. Every closed execution records a verified PR or stored report.

## Quickstart: local source preview

Use CPython 3.14, Git and Go 1.27.4 (see [server/go.mod](server/go.mod)).
From a clean checkout's root in PowerShell, install the Python client/admin tooling:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock -e .
```

In a **fresh shell with no existing Phalanx configuration**, build and run a disposable
Go server using the checked-in Scribe assets. Each run creates a new temporary directory,
database and process-local credentials; this is not an installation or an upgrade:

```powershell
$preview = Join-Path ([System.IO.Path]::GetTempPath()) ("phalanx-preview-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $preview | Out-Null
go -C server build -trimpath -buildvcs=false -o "$preview\phalanx-server.exe" ./cmd/phalanx-server
if ($LASTEXITCODE -ne 0) { throw "Go build failed" }
$env:PHALANX_OWNER_TOKEN = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PHALANX_RUNNER_TOKEN = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
$env:PHALANX_DB = Join-Path $preview "phalanx.sqlite3"
$env:PHALANX_LOCAL_BOARD = "1"
.\.venv\Scripts\python.exe -m phalanx server initialize
if ($LASTEXITCODE -ne 0) { throw "Database initialization failed" }
& "$preview\phalanx-server.exe" --host 127.0.0.1 --port 8000 --assets "$PWD\phalanx\static"
```

Port 8000 must be unused; do not stop an existing server to make room.
From a second PowerShell shell, verify health:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

Open `http://127.0.0.1:8000/operator/` directly, never through a proxy or tunnel
([local-board security](docs/work-items.md#operator-work-board)). Stop with Ctrl+C;
close the preview shell to discard its credentials. The disposable data stays in `$preview`.
For a durable install, macOS/Linux setup, verified packages and executing agent work,
follow [Install Phalanx](docs/install.md). Existing installations use the resume guide below.

### Local PostgreSQL alternative

SQLite remains the default. Explicit PostgreSQL 17 operation uses the same Go
API, Scribe and Python HTTP clients, with no Google credentials or SDK.
The [disposable Compose quickstart](server/containers/README.md) provides pinned
Linux/amd64 containers, generated private credentials, an explicit migrator and
retained-volume restart instructions for PowerShell and POSIX shells.
See [local acceptance evidence](docs/pilots/postgresql-local.md) and
[configuration](docs/configuration.md#local-storage-modes) before selecting it.
The native [`phalanx-postgres` admin](server/internal/postgres/README.md) initializes,
migrates, imports SQLite (including retained schema-26 stores), backs up and restores;
it never starts HTTP. The Compose workflow does not convert an existing muster or
deploy Cloud Run/Cloud SQL.

## Resume an existing install

Use [Resume an existing install](docs/resume.md) with the recorded muster directory,
database path and stored tokens. Do not repeat new-install initialization or replace
credentials. Coordinate service changes through the
[service-owner rollout](docs/deployment.md#existing-runtime-reviewed-adoption-not-a-rename).

[Direct muster discovery and status](docs/configuration.md#direct-muster-discovery-and-status)
covers locator precedence, private configuration and status commands. For contributor
checks and shared fixtures, use [Develop Phalanx](docs/development.md).

## Documentation

- [Install Phalanx](docs/install.md): first-time setup, credentials and repository trust.
- [Run your own Phalanx](docs/self-host.md): checklist of every per-owner value a new self-hoster supplies.
- [Deployment tooling](docs/deployment.md): templates, service ownership and reviewed rollout.
- [Windows API supervision](docs/windows-api-supervisor.md): opt-in foreground ownership, stop receipts and restartable generation records.
- [Go server](server/README.md): server environment, local PostgreSQL runtime and contributor checks.
- [PostgreSQL admin](server/internal/postgres/README.md): schema, roles, read-only backup role and SQLite import mapping.
- [PostgreSQL containers](server/containers/README.md): disposable Compose workflow and container lifecycle.
- [Go server releases](docs/go-server-release.md): package verification, cutover and current-data rollback.
- [Resume an existing install](docs/resume.md): restart order and existing-state recovery.
- [Configuration](docs/configuration.md): environment, muster discovery, capacity and reconciler settings.
- [Work items](docs/work-items.md): intake, issue import, questions and the operator board.
- [Direct path](docs/direct-path.md): Captain shifts, schedules, scouting and GitHub observation.
- [Direct sessions](docs/direct-sessions.md): runtime-neutral session and dispatch contracts.
- [Writer operations](docs/writer-operations.md): publication, validation flags and delivery.
- [Recovery](docs/recovery.md): writer replacement, troubleshooting, SQLite/PostgreSQL backup and restore, and SQLite import.
- [Architecture](docs/architecture.md): implementation map and ownership diagrams.
- [HTTP runtime decision](docs/python-server-deprecation.md): supported components and archived migration history.
- [API reference](docs/api.md): routes, scoped attempts and correlated timelines.
- [Develop Phalanx](docs/development.md): tests, CI, fixtures and transactions.
- [Validation policy](docs/validation-policy.md): trusted local checks and required GitHub checks.
- [Observed usage](docs/usage.md): optional display-only usage and coverage.
- [Decision log](docs/decisions.md): recorded design and operating decisions.
- [Dashboard](DASHBOARD.md): Scribe design and interaction reference.

Design references: [spec](SPEC.md), [state machine](STATE_MACHINE.md),
[roadmap](ROADMAP.md) and [implementation plan](IMPLEMENTATION_PLAN.md).
Historical [pilot reports](docs/pilots/), the [HTTP migration archive](docs/archive/README.md)
and the finished [PostgreSQL conversion plan](docs/archive/postgresql-conversion.md)
are evidence, not current setup instructions. Open [state-machine.html](state-machine.html)
locally for the hand-maintained lifecycle diagram.
