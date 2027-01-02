# Architecture

This map shows who owns which state and which component performs each step. It describes
shipped code, not what a particular installation has deployed. [SPEC.md](../SPEC.md) defines
the product, [STATE_MACHINE.md](../STATE_MACHINE.md) owns transitions and
[direct sessions](direct-sessions.md) specifies the coordination contract.

Package ownership lives in each package's doc comment under [`server/internal/`](../server/internal);
start with [`application`](../server/internal/application/application.go) and
[`storage`](../server/internal/storage/store.go). Storage backends and hosting are described in
[storage and deployment modes](../README.md#storage-and-deployment-modes) and the
[server README](../server/README.md). Commands are listed by `python -m phalanx --help`;
the [installation](install.md), [work item](work-items.md) and
[writer operations](writer-operations.md) guides show how to use them.

## Components and ownership

```mermaid
flowchart LR
    accTitle: Direct-session component ownership
    accDescr: Only the API owns queue state. Writers publish PRs; the reconciler reads provider facts and handles source issues after verified check-in.
    Owner["Owner CLI / explicit issue import"] -->|Owner bearer: intake, replies, steering| API
    Receiving["Native session receiving direct owner work"] -->|Owner-authenticated intake, even without local pickup| API
    Receiving -->|Optional local pickup using the verified native binding and existing receipt| Captain
    Board["Scribe browser"] -->|Same-origin reads; owner bearer for intake| API
    Keeper["Runtime-scheduled keeper"] -->|Native session tools| Captain
    Charter["Operator charter and shift config"] --> Captain
    Captain["Native Captain chat: shift"] -->|Runner or owner bearer: bindings, actions, heartbeat| API
    Captain -->|Time-bounded batch of fenced issue-scout pages; local GitHub credential| GH
    Captain -->|Read-only placement: wake hint only| Writable["Writable Captain with its own registration"]
    Captain -->|Writable placement: native launch and confirmation| Writer
    Writable -->|Native launch and confirmation| Writer
    Captain -->|Writable placement: due batches under local lock| Maintenance["Direct maintenance receipt"]
    Writer["Native writer session: work"] -->|Scoped bearer: attempts, progress, results, questions| API
    Writer -->|Work in isolated item worktree| Git["Local Git and GitHub credentials"]
    Git -->|Push and publish; authorized auto-merge only| GH["GitHub PR, checks, reviews and merge"]
    Reconciler["Independent reconcile process"] -->|Read PR, checks, feedback and merge facts| GH
    Reconciler -->|Comment and close fully delivered source issues| GH
    Reconciler -->|Read mapped checkout; serial trusted checks| Scratch["Private reconciler scratch worktree"]
    Reconciler -->|Runner bearer: observations, local-check facts, issue closure claims and outcomes, heartbeat| API
    API["HTTP API: server-owned transitions"] --> DB[("Server store: SQLite (local default) or PostgreSQL (Cloud SQL in production)")]
```

Arrows name the caller, not an API push channel. Scribe uses [adaptive polling](../DASHBOARD.md#performance-and-data).
Native sessions verify their own runtime bindings; the API does not attest those
identities. Captains inspect native sessions themselves; writers submit their own results. The
reconciler does not launch sessions or merge PRs. Its only GitHub writes are
[source-issue closures](direct-path.md#run-the-github-reconciler) after a verified full delivery.
The [Windows deployment launcher](self-host.md#windows-reconciler-restart) owns the
reconciler process tree. Server transactions remain the boundary for complete writes.

| Boundary | Authoritative state / responsibility | Implementation |
| --- | --- | --- |
| API and database | Items, dependencies, executions, attempts, questions/replies, reports, bindings, actions, observations and flags; atomic transitions and finalization | [Go startup](../server/cmd/phalanx-server/main.go), [application](../server/internal/application), [SQLite](../server/internal/sqlite), [PostgreSQL](../server/internal/postgres), SQLite [offline admin](../server/cmd/phalanx-server/admin.go), PostgreSQL [offline import/backup/restore](../server/internal/postgres/pgadmin); shared [item branch naming](../phalanx/transitions.py) |
| Python API clients | One authenticated, no-redirect transport, shared repository-remote lookup and bounded execution pagination, and shared CLI JSON output | [API client](../phalanx/api_client.py), [JSON utilities](../phalanx/json_utils.py) |
| GitHub | PR identity, actual head/base, checks, feedback, merge and deployment facts | [GitHub reader](../phalanx/github.py), [native reconciliation](../server/internal/application/reconciliation.go) |
| Captain runtime | Native launch/discovery, charter-delegated intake, coordination, escalation, shift handoff and cleanup | [shift client](../phalanx/shift.py), [shift CLI](../phalanx/shift_cli.py), [client check](../phalanx/client_check.py), [archive checks](../phalanx/shift_archive.py), [Codex path-based launch](../phalanx/codex_threads.py), [Claude Code Captain start, handoff and keeper](../phalanx/claude_captain.py), [readiness](../phalanx/claude_readiness.py), [charter and shift config](../phalanx/charter.py), [Captain prompt](../phalanx/prompts/captain.md), [intake policy](../phalanx/prompts/intake.md), [keeper prompt](../phalanx/prompts/keeper.md) |
| Pickup projection | Routing, Captain-local launch readiness, capacity, holds, waits and flags shown on the board and to writers, plus [owner-directed Captain transfer](direct-sessions.md#owner-directed-captain-transfer) | [captains](../server/internal/application/captains.go), [pickup](../server/internal/application/pickup.go), [operator views](../server/internal/application/operator.go) ([lists](../server/internal/application/operator_list.go), [timeline](../server/internal/application/operator_timeline.go)), [flags](../server/internal/application/flags.go) |
| Scribe browser | Board rendering, Markdown, authenticated fetches and forms; session targets are resolved by the server | [static assets](../server/assets), [session targets](../phalanx/session_links.py) |
| Writer runtime | Implement, run repository checks, self-review, commit, publish, and fix its primary PR through delivery | [native writer binding](../server/internal/application/writers.go), [work CLI](../phalanx/work_cli.py), [worker prompt](../phalanx/prompts/worker.md); [host publication](sandboxed-publication.md) for [sandboxed writers](../phalanx/publication.py) |
| Execution host | Mapped checkouts, isolated item worktrees, Git credentials, prepared checks environments, scoped credential files and artifacts | [workspaces](../phalanx/workspaces.py), [Git execution](../phalanx/git.py) ([settings](repository-git-settings.md)), [configuration](configuration.md) |
| Direct maintenance and handoff | Local cadence and exact worktree receipts; durable Captain lineage carries native cleanup obligations without granting native authority | [batch client](../phalanx/maintenance.py), [removal fence](../phalanx/reclaim_fence.py), [archive checks](../phalanx/shift_archive.py), [operator guide](worktree-inventory.md) |
| PostgreSQL wake coordination | Database-wide reservation, creator and drain fences, and ordered rollout audits; the receiver and external producers share this row. | [application](../server/internal/application/wake.go), [additive schema](../server/internal/postgres/migrations/010_maintenance_wake.sql), [design](cloud-run-scale-to-zero.md) |
| Reconciler | Post independent provider observations, share default-branch [quarantine soak](flaky-tests.md) evidence across writerless monitors, maintain flaky-test suspicion flags, reconcile source issues after check-in, run trusted local checks serially, and notify on owner-needed flags | [reconciler](../phalanx/reconciler.py), [soak evidence](../phalanx/quarantine.py), [issue closure client](../phalanx/issue_closure.py), [server claims and outcomes](../server/internal/application/issue_closure.go), [validation policy](validation-policy.md) |
| Observed usage | Optional allowlisted native writer measurements, separate from lifecycle state | [contract](usage.md), [native projection](../server/internal/application/usage.go) |
| Provider quota | Captain-reported quota from verified provider sources per runtime/account, with an optional owner threshold that applies scoped pauses | [contract](work-items.md#provider-quota-monitoring), [collectors](../phalanx/quota.py), [native projection](../server/internal/application/quota.go) |
| Periodic issue scouting | Owner settings, cursor and fenced page claims on the server; the local credential verifies the configured identity; ordinary intake owns admitted work | [native server](../server/internal/application/scout.go), [wake client](../phalanx/issue_scout_client.py), [activation](direct-path.md#periodic-github-issue-scouting) |

Execution clients never open the queue database; SQLite `phalanx-server initialize`, `backup` and
`restore` are server-host-only administration. Local credential and pending-intent files support
launch replay and exclusion; they are not execution journals.

Startup and maintenance loops remain the defaults. The opt-in
[maintenance receiver](../server/README.md#maintenance-receiver) runs fenced,
[bounded passes](../server/internal/application/maintenance.go).
The [hosted external mode](cloud-run-maintenance-rollout.md) replaces both loops,
records the audit epoch before listening, and schedules Cloud Tasks from committed
state before responding. Cloud Scheduler recovers missed wakes every five minutes.
GitHub and worktree duties remain local.

## One writer, separately fenced stages

```mermaid
sequenceDiagram
    accTitle: Writer launch, stage results and delivery verification
    accDescr: A Captain registers and confirms one native writer. Separately fenced stage results advance through publication. The reconciler posts GitHub facts and the API verifies output.
    participant C as Native Captain
    participant A as HTTP API and SQLite
    participant W as Native writer in item worktree
    participant G as GitHub
    participant R as Reconciler
    C->>C: Verify checkout/base, prepare worktree and pending nonce/credential
    C->>A: Register writer intent (expected version, token digest)
    A-->>C: Binding and eligible first attempt
    C->>W: Launch once by nonce using native tools
    C->>A: Confirm native session ID/link
    W->>A: work status / next
    loop Development and self-review
        W->>W: Perform stage, repository checks/review where required
        W->>A: Submit result pinned to attempt, stage and version
        A-->>W: End attempt, bind next runnable attempt or wait
    end
    W->>G: Push item branch, open or reuse one primary PR at explicit base
    W->>A: Publication result with primary PR URL
    A-->>W: Delivery wait, no open attempt, writer stays registered
    opt Actionable delivery flags
        W->>A: Request Building; wait for granted allocation
        W->>G: Fix checks, feedback or conflicts on the same PR
        W->>A: Release Building with reviewed publication head
    end
    R->>G: Read exact PR, checks, feedback and verified merge facts
    R->>A: Timestamped observation (no worker attempt)
    A->>A: Derive flags, verify requested output, close and end writer
    Note over A,G: Ready-only stops before owner merge, checked-in waits for GitHub merge
```

Stage order and transitions are defined in [STATE_MACHINE.md](../STATE_MACHINE.md). The
merge gates a writer must satisfy before merge or auto-merge are in
[writer operations](writer-operations.md#merge-decision-before-auto-merge); the reconciler's
observations do not certify independent review. Writer capacity limits are
[settings](../SPEC.md#settings-and-dispatch-gates).

## Deployment and recovery boundaries

```mermaid
flowchart TB
    accTitle: API service and execution-host deployment boundaries
    accDescr: The API service owns its SQLite or PostgreSQL store and server administration. The execution host owns native sessions, item worktrees, private credentials and reconciler scratch checks. Clients use authenticated API requests.
    subgraph Service["API service host"]
        Supervisor["One operator-owned supervisor"] --> Server["One API process plus Scribe assets"]
        Server --> Store[("SQLite or PostgreSQL")]
        Admin["Server-host backup / restore"] --> Store
    end
    subgraph Host["Execution host"]
        Runtime["Native runtime schedules: keeper and Captains"] --> Sessions["Registered writer sessions"]
        Sessions --> Trees["Item worktrees and private Git credentials"]
        Observe["One reconciler per scratch directory"] --> Scratch["Private temporary check worktrees and OS lock"]
        Settings["Private configs, charter, prepared checks environments"]
    end
    Runtime -->|Authenticated API requests| Server
    Sessions -->|Scoped authenticated API requests| Server
    Observe -->|Authenticated reads and observations| Server
    Trees -->|Git / GitHub writes| Provider["GitHub"]
    Observe -->|Read only| Provider
    Browser["Scribe browser / owner CLI"] -->|HTTP locally; HTTPS when hosted| Server
```

These are ownership boundaries. Production runs the API on Cloud Run with Cloud SQL
PostgreSQL; a local API and execution host may be the same machine. The API does not need
checkout mappings or GitHub credentials.
One supervisor owns each service; templates do not install a supervisor, launch sessions
or deploy themselves. Adopting new code on an existing installation is a reviewed
[service-owner operation](deployment.md#standing-authority-for-compatible-upgrades); source merge
is not installation evidence.

After an API restart, bindings, attempts, replies and outputs survive in the store. After a
Captain loss, existing writers and the reconciler continue, and a keeper or fresh Captain
reconciles API, GitHub and native inventory. Launch reservation, native creation and writer
confirmation are separate effects, not a transaction. Stale heartbeat or progress flags never
prove a process stopped, and an HTTP 401 ends a writer's control access. Follow
[resume](resume.md) and [recovery](recovery.md).
