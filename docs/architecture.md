# Relay-free direct-session architecture

This implementation map describes shipped code, not proof that a particular installation has deployed it.
[SPEC.md](../SPEC.md) defines the product,
[STATE_MACHINE.md](../STATE_MACHINE.md) owns transitions, and
[direct sessions](direct-sessions.md) specifies the coordination contract.

**Relay-free does not mean server-free.** The retired relay was the Captain chat
transport used by the old scheduling loop. The HTTP API and Scribe dashboard
are still components, supported by the packaged Go server.
The old `captain`, `relay` and `attended*` CLI paths,
numbered slots, runner-only PR executors and client SQLite journals are retired.
Historical decisions and pilot
results referring to them are not instructions for a second execution path.

**Storage.** The Go server stores state in local SQLite by default or, when
explicitly selected, a dedicated PostgreSQL 17 database
([schema and runtime contract](../server/internal/postgres/README.md)). Both
backends share one typed storage boundary and Go state machine; PostgreSQL adds
typed queries, a bounded database-serialized transaction engine and an opt-in
container listener with bounded shutdown
([container workflow](../server/containers/README.md)). Python offline admin
delegates PostgreSQL initialize, SQLite import and backup/restore to a verified
native binary on the server host, never to runners
([recovery](recovery.md#local-postgresql-offline-recovery)). The
[local acceptance record](pilots/postgresql-local.md) covers integrated clients,
two-process concurrency, import and current-state recovery. SQLite ownership
and supervisor behavior are unchanged. Local container evidence does not validate
the hosted deployment; production cut over to Cloud Run + Cloud SQL on 2026-12-03.
Provisioning stays operator-managed outside this repository; main commits roll out through
the [deploy workflow](deployment.md#automatic-cloud-run-deployment)
([storage and deployment modes](../README.md#storage-and-deployment-modes)).
The finished conversion plan is [archived](archive/README.md).

The [native Go server](../server/README.md) implements the public
HTTP/application/schema26 SQLite families with native Go regression vectors.
Its [versioned entrypoint and existing launch adapter](go-server-release.md) are the
supported launch path, not proof of any installation's live package/revision.
Python clients, reconciler, offline admin, request models, lifecycle vocabulary
and the canonical SQLite schema remain supported; see the
[runtime decision](python-server-deprecation.md). The retired Python server-domain
implementation is deleted: lifecycle decisions, flags, pickup and operator
projections exist only in Go. HTTP test fixtures call the real Go server;
bulk load and historical-state fixtures use plain SQL, not a Python state machine.
Historical immutable-source/raw-wire/current-data evidence and
[owner-approved named transport limits](archive/http-server-migration.md#411-separately-approved-named-transport-changes)
remain separate from exact-head review, required CI and installation adoption.

| Supported native boundary | Responsibility |
| --- | --- |
| `server/internal/httpapi` | Declarative route table with typed operations, per-method role/body/origin rules and handlers; scope/browser authority, exact response/error projection, Scribe/static assets and pinned documentation |
| `server/internal/contract` | Native JSON/presence/default/model validation, RFC3339 timestamps, loc/msg issues and historical receipt digest canonicalization |
| `server/internal/application` | Authoritative atomic workflows, writer/capacity continuation, reconciliation, usage, scouting, pickup/flags/operator projection and existing finalization/refresh jobs |
| `server/internal/storage` | Backend-neutral typed records, `Store` transaction callbacks, `Tx` persistence operations, operator filter values and storage errors; no SQL, driver or domain state machine |
| `server/internal/sqlstore` | Shared typed queries, row decoding, operator matching and finalization savepoints; explicit dialect fragments, PostgreSQL bytea/placeholder binding and query-boundary error translation |
| `server/internal/sqlite` | Default local schema26 storage: driver diagnostics, connection-local PRAGMAs, admission, rollback and unknown-commit outcomes; no migration or new scheduler |
| `server/internal/postgres`, `server/cmd/phalanx-postgres` | PostgreSQL diagnostics, capped runtime connections, pre-BEGIN schema locks, serialized READ COMMITTED writes, repeatable read snapshots and explicit versioned administration |
| `server/internal/instancelock` | Database-adjacent sole-instance lock |
| `server/cmd/phalanx-server`, `server/package.py`, `phalanx/deployment.py` | Versioned Go binary/assets selected through `server.go_binary` or `--go-binary` under the existing supervisor; no live adoption or client replacement |
| `server/Dockerfile`, `server/containers` | Pinned non-root read-only Linux/amd64 API/admin images and isolated local PostgreSQL Compose/acceptance harness; no deployment or muster mounts |
| `phalanx/windows_supervisor.py`, `phalanx/windows_task.ps1` | Opt-in same-task foreground Windows Job containment, retained-native-handle exact-task stop and exclusion receipts; stop disables only the exact owned task before instance stop to exclude trigger relaunch; no uninstrumented live-tree adoption or other task mutation; [operator boundary](windows-api-supervisor.md) |
| `server/release.py`, `tests/windows_supervisor_rehearsal.py` | Verified Go package regressions and isolated Windows ownership/restart proof; no historical source exports or Python HTTP oracle |

Application display and scouting use native Go whitespace and case handling;
Python-only ASCII information separators and special case aliases are not emulated.
Displayed reasons redact tokens, authorization values and secret assignments before
truncation. Dependency waits use ordinary typed JSON, and flags share the existing
UTC timestamp formatter. Historical receipt digest canonicalization remains isolated
in contract `json.go`; public validation patterns and loc/msg messages are unchanged.

Scribe files use `http.ServeContent` for GET/HEAD, byte ranges (including multipart),
conditional requests and cache validators. Range syntax and error responses follow
Go's standard library rather than the retired Python server's parser. Asset paths
must be local regular files without symlink components; `os.Root` confines opens
to the configured asset directory even if paths change concurrently. The shell
and assets carry CSP, no-referrer and nosniff headers.

## Components and ownership

```mermaid
flowchart LR
    accTitle: Direct-session component ownership
    accDescr: Owners, Scribe, Captains, scoped writers and the reconciler call the API. Only the API owns queue state. Writers publish to GitHub and the reconciler reads provider facts.
    Owner["Owner CLI / explicit issue import"] -->|Owner bearer: intake, replies, steering| API
    Board["Scribe browser"] -->|Same-origin reads; owner bearer for intake| API
    Keeper["Runtime-scheduled keeper"] -->|Native session tools| Captain
    Charter["Operator charter and shift config"] --> Captain
    Captain["Native Captain chat: shift"] -->|Runner or owner bearer: bindings, actions, heartbeat| API
    Captain -->|One fenced issue-scout page per existing wake; local GitHub credential| GH
    Captain -->|Native launch, confirm, coordinate| Writer
    Writer["Native writer session: work"] -->|Scoped bearer: attempts, progress, results, questions| API
    Writer -->|Work in isolated item worktree| Git["Local Git and GitHub credentials"]
    Git -->|Push and publish; authorized auto-merge only| GH["GitHub PR, checks, reviews and merge"]
    Reconciler["Independent reconcile process"] -->|Read PR, checks, feedback and merge facts| GH
    Reconciler -->|Read mapped checkout; serial trusted checks| Scratch["Private reconciler scratch worktree"]
    Reconciler -->|Runner bearer: observations, local-check facts, heartbeat| API
    API["HTTP API: server-owned transitions"] --> DB[("Server store: SQLite default / explicit local PostgreSQL")]
```

The arrows name the initiating caller, not an API push channel. Scribe polls the API;
Captains inspect native sessions themselves; writers submit their own results.
The reconciler also reads registered repositories and execution pages from the API.
Execution pages supply each execution's current target, publication mode and requested
target branch, so a pass does not fetch individual item details. Writer preparation
verifies the mapped checkout once before fetching and pinning the origin base; the
resulting item worktree still receives its own identity and dirty-state inspection.
It does not launch sessions, write GitHub, or merge PRs.

| Boundary | Authoritative state / responsibility | Implementation |
| --- | --- | --- |
| API and database | Items, dependencies, executions, attempts, questions/replies, reports, bindings, actions, observations and flags; atomic transitions and finalization | [Go startup](../server/cmd/phalanx-server/main.go), [application](../server/internal/application), [SQLite](../server/internal/sqlite), [PostgreSQL](../server/internal/postgres); Python offline [store/admin](../phalanx/server_admin.py), shared [transitions](../phalanx/transitions.py) |
| Python API clients | One authenticated, no-redirect transport with explicit full routes, HTTP status/details and uncertain-mutation diagnostics; shared CLI JSON output | [APIClient.call](../phalanx/api_client.py), [print_json](../phalanx/json_utils.py) |
| GitHub | PR identity, actual head/base, checks, feedback, merge and deployment facts | [GitHub reader](../phalanx/github.py), [native reconciliation](../server/internal/application/reconciliation.go) |
| Captain runtime | Native launch/discovery, charter-delegated intake, coordination, trust-block escalation, shift handoff and creator-owned cleanup | [shift client](../phalanx/shift.py), [Captain prompt](../phalanx/prompts/captain.md), [intake policy](../phalanx/prompts/intake.md), [keeper prompt](../phalanx/prompts/keeper.md) |
| Pickup projection | Routing/pickup select only live active registrations. Request-local capacity/rework, holds and native availability snapshots feed board validators and rows; writer reads derive only their execution's flags, sharing capacity with the binding | [captains](../server/internal/application/captains.go), [pickup](../server/internal/application/pickup.go), [operator views](../server/internal/application/operator.go), [flags](../server/internal/application/flags.go) |
| Scribe browser | Shared DOM/SVG/link and request-deadline helpers, visible-page board rendering with root-delegated row/toolbar/form/tooltip controls and one theme function, Markdown rendering, fetch/auth transport, and shell-owned response projections and form/dialog wiring. Unchanged read snapshots retain section and expanded-detail nodes; document listeners handle only outside dismissal and visibility refresh. Recorded session targets are resolved by the server, not inferred by the browser. | [helpers](../phalanx/static/operator-helpers.js), [board](../phalanx/static/operator-board.js), [Markdown](../phalanx/static/operator-markdown.js), [HTTP](../phalanx/static/operator-http.js), [shell](../phalanx/static/operator-shell.js), [session targets](../phalanx/session_links.py) |
| Writer runtime | Implement, run repository checks, self-review, commit, publish, and fix its primary PR through delivery | [native writer binding](../server/internal/application/writers.go), [work CLI](../phalanx/work_cli.py), [worker prompt](../phalanx/prompts/worker.md) |
| Execution host | Mapped checkouts, isolated item worktrees, Git credentials, prepared checks environments, scoped credential files and artifacts | [workspaces](../phalanx/workspaces.py), [configuration](configuration.md) |
| Reconciler | Read provider facts independently, post timestamped observations, run trusted local checks serially and notify on owner-needed flags | [reconciler](../phalanx/reconciler.py), [validation policy](validation-policy.md) |
| Observed usage | Optional allowlisted cumulative native writer measurements, separate from lifecycle state; read-only native tools transport through existing authorized runtime passes | [contract](usage.md), [server validation](../server/internal/contract/usage.go), [native projection](../server/internal/application/usage.go), [schema](../phalanx/schema.py) |
| Periodic issue scouting | Owner settings, due/cursor, fenced page claims, retry and source/owner-decision metadata in server SQLite; local credential verifies configured login/ID; ordinary intake owns admitted work | [native server](../server/internal/application/scout.go), [wake client](../phalanx/issue_scout_client.py), [activation](direct-path.md#periodic-github-issue-scouting) |

Operator summary waits are selected in Go application `operator.go`: writerless queued
work uses only `pickup.decision`; otherwise Building acquisition, delivery rework/handoff,
persisted waits, prerequisites, retained-writer queue controls and unconfirmed launch
waits take precedence in that order. The projection reuses the request-local context
and performs no additional reads.

Captain list details (intents, successors, cleanup counts and ended writers) use
page-wide queries, with the 100-ended-writer limit applied separately to each Captain.
Owner-only [registry removal](api.md#removing-obsolete-captain-registrations) stores
an immutable `captain-removal` receipt keyed by Captain ID in existing receipt storage.
Registry reads exclude these tombstones while historical Captain/writer/action rows
remain intact. Native non-live verification belongs to the operator, not the server.
Archive safety uses retained historical registrations/successors independently
of current registry projections, so cleanup never waives or invents handoff completion.
Flags share one request-local live-Captain snapshot with pickup and hold decisions;
native-session archive membership and latest overdue-work actions are also read in batches.

Execution clients never open the queue database. `server initialize`, `server backup` and `server restore`
are explicit **server-host-only administration**, not an alternative client state path.
The API and reconciler reuse the storage-free [own-process priority helper](../phalanx/priority.py);
the reconciler never imports server-host administration or queue storage for scheduling.
Local credential/pending-intent files and OS locks support launch replay and exclusion;
they are not local execution journals. Unpushed work remains on its host.
Writer display names are task-first and may collide or change. Verify the full nonce
in kickoff/metadata and the registered native ID; titles are not writer identity.
API transport loss does not gate physical work under that same live writer's verified held
allocation and authorization. The [outage protocol](writer-operations.md#control-plane-outages)
defers bookkeeping through existing fenced results and GitHub observations; it adds no local
queue, offline transitions or admission bypass.

## Typed storage boundary

Application and HTTP code depend on `internal/storage`, not SQLite or
`database/sql`. `Store.Read`/`Write` invoke a typed `Tx` callback once; the
transaction retains its snapshot/admission through cleanup. Missing records,
storage failures, recoverable finalization savepoints and unknown commits cross
that boundary as storage-owned errors. Both backends embed the same
`internal/sqlstore.Tx`. Its query/scan wrappers map missing rows to
`storage.ErrNotFound` and apply the backend's driver-error classifier before
application callbacks inspect results. Historical SQLite failure names and HTTP
contention messages are retained; admission/cleanup and commit uncertainty remain
backend-owned.

The application still owns filter validation, cursor scope/candidate windows,
projections and all lifecycle decisions. Optional `storage.OperatorFilter` values
reach the shared SQL layer, which constructs parameterized matching SQL, including
literal text and PR-number search. Explicit dialect fragments preserve SQLite
JSON/INTEGER/REAL behavior and PostgreSQL lossless bytea/JSON helpers, ordinals and
bytewise aggregates. Records and receipt response bytes cross unchanged. Backend
selection and physical schemas are unchanged; there is no runtime SQL dialect
emulator or per-backend copy of the typed transaction methods.

### SQLite contention and request threads

Go's `internal/sqlite` owns read-only/read-write pools (eight/one idle connections,
unlimited active connections), transaction leases, DELETE/EXTRA/FK and alternating
FIFO-writer/read-batch admission. Concurrent readers retain admission through
COMMIT/rollback and connection cleanup; failed cleanup discards uncertain connections.

Captain lists capture consistent ordered inventories/details before decoding/projecting
outside SQLite. Availability preserves heartbeat/rowid and runtime precedence without
per-session SQL JSON expansion. Flags project responses after COMMIT.

`internal/application` owns atomic workflows and durable jobs. Accepted work outlives
disconnects; shutdown drains work and closes pools before releasing the OS lock.

Two-second busy and four-second admission bounds remain unchanged. Interrupted waiters
remove counts. Contention returns **503**, `Retry-After: 1`; retry original keys/fences.
Unknown commits require reconciliation; backup may outwait busy bounds.

See [transaction guidance](development.md#route-permissions-and-transactions),
[contention tests](../tests/test_contention.py) and the [production probe](../tests/envelope_probe.py).
[Adoption remains operator-owned](deployment.md#standing-authority-for-compatible-upgrades).

## Intake and supported commands

The [CLI dispatcher](../phalanx/__main__.py) exposes `register`, `intake`, `ingest-issue`,
`inspect`, `inbox`, `reply`, `cancel`, `onboard`, `shift`, `work`, `reconcile`, `muster`,
`deploy` and server-host `server initialize|backup|restore`. `phx` in the guides is a configured
local shorthand, not a separately installed executable.

- Owner `intake`, the owner API and Scribe's **New work item** use the same intake
  contract. Intake defaults to `checked_in`; choose `report`, `ready_for_check_in`
  or a draft publication ceiling explicitly.
- `ingest-issue` reads a registered github.com issue/comments with the local GitHub
  credential and submits an immutable snapshot. It is not a webhook, poller or sync.
- Optional periodic scouting is a separate, owner-enabled part of `shift wake`, with a
  durable server cursor and no separate scout session/scheduler. Other-author decisions
  use Scribe Needs you. Claim/completion/failure and metadata survive Captain rotation;
  bodies are only stored in admitted work, not scout diagnostics.
- `onboard` registers/verifies a remote, clone, mapping and proposed validation entry.
  The operator still prepares checks environments, copies reconciler mappings and
  grants runtime trust. It does not start sessions.
- `shift` is a client used **inside a native Captain chat**, not a background Captain
  loop. Runtime schedules wake Captains and the keeper. `shift current` reads the server's
  unique live active registration across all history; native tools verify its binding/link
  before off-shift chats forward owner input. The tracked
  [forwarding section](../phalanx/prompts/forwarding.md) is composed into Captain/keeper prompts
  and handoffs; retained chats require an explicit relay after deployment.
  The Captain prompt owns coordination, rotation, startup and creator-cleanup rules; the keeper
  loads those sections for recovery, and the wake briefing resumes that canonical workflow.
  Shared rules are referenced rather than copied into each prompt.
- `work` runs from the item's worktree and reads its scoped credential from the Git
  directory. Do not copy it, expose it or substitute the Captain's runner token.
  `work question` reuses the versioned result/question/reply path in `intake`/`waits`:
  the bound writer may omit an attempt only for a structured delivery external-wait question.
  The existing inbox/Scribe Needs-you projection exposes it; the owner reply queues that
  same writer's next delivery attempt without a parallel journal or scheduler.
- `muster status` discovers existing configuration and reads authenticated API status.
  It and `onboard` add `registries.py`'s informational npm/PyPI/Go reachability probe
  ([CI fallback](registry-fallback.md)).
  `deploy init` separately creates new-install templates; neither is a process watchdog.

See [installation](install.md), [work items](work-items.md), [writer operations](writer-operations.md)
and [API reference](api.md) for executable examples and the API contract.

Direct clients share no-redirect HTTP and API URL validation in `api_client.py`,
checkout-confined Git execution in `git.py`, and JSON decoding/atomic writes in `json_utils.py`.
Checkout identity verification uses `WorkspaceManager` (configured origin, before transport rewrites);
server flags use `flag_models.flag`, and GitHub remote recognition uses `pr_models.github_repository`.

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

PR stages are `development -> self_review -> publication -> delivery`. Self-review
findings return to development. Publication records one primary PR, then delivery
normally waits without an open attempt. Ready-mode delivery fixes stay on that PR,
without stage results; after an owner reply queues delivery, the writer resumes,
acts on the reply and submits success. A changed draft-only head instead queues
self-review, then republication of the same PR URL.

Reports use `report_drafting -> report_review -> report_storage`. Review and storage
name the exact content-addressed draft. The server stores the reviewed report and
terminal output atomically, retrying finalization without redrafting.

Status is separate from stage. Input, dependency, retry and external waits retain
the writer; pause blocks new registrations and Building acquisitions, not an allocated writer's stage continuation.
Writer bindings have no timed expiry. Nonce replay, expected versions and stopped-session
attestation prevent duplicate writers and stale submissions, not runtime trust or review.
Attempts contain only stage timing and identity; results check the live writer-to-attempt
binding in the write transaction. There are no runner leases, scheduled external rechecks
or separate historical-worker records. Scribe gets native session identity from writers.

The writer self-review stage is not a second independent PR reviewer. GitHub reviews,
checks and repository rules still apply. The generated writer instructions require the
[merge decision gates](writer-operations.md#merge-decision-before-auto-merge) **before**
merge or auto-merge activation.
Publication can finish first with auto-merge off and the same writer waiting in delivery.
This prompt boundary adds no engine approval predicate, review agent or lifecycle stage.
Self-review and previous-head/content-only approval cannot satisfy independent final review.
GitHub's formal approval-count zero is not a charter waiver. Existing writer evidence
channels retain reviewer/verdict/scope/SHA but do not authenticate a NON-AUTHOR issuer;
missing/stale independent evidence remains a pre-merge instruction obligation.
The reconciler's observations do not certify that review. Trusted local-check failures
are flags, not another Phalanx delivery gate. Required ready checks come from trusted
policy; missing policy is not success. A verified merge into the target by anyone
completes either PR target, with `merge` or combined `squash_or_rebase` provenance.
Ready-only writers never merge or enable auto-merge. Later owner merges can enrich
completed ready outputs and release check-in dependencies without restarting writers.
Optional deployment checks observe the delivered **merge commit**; they are flags,
not stages, and never reopen delivery.

Owner-authenticated `intake.steer` also allows acceptance-criteria-only edits during attempt-free
delivery external waits, using the existing version fence and before/after timeline audit. This
supports [explicit ordinary-performance classification](writer-operations.md#bounded-performance-work)
without replacing writers or changing lifecycle/capacity/ceilings. Captain material-event messages
reuse existing bounded reconciliation/refill; there is no event bus or new scheduler. Runtime
installation, complete schema rehearsal and retained-instruction adoption remain
[separate operator receipts](deployment.md#coordination-policy-adoption-boundary), not source-merge evidence.

## Deployment and recovery boundaries

```mermaid
flowchart TB
    accTitle: API service and execution-host deployment boundaries
    accDescr: The API service owns persistent SQLite and server administration. The execution host owns native sessions, item worktrees, private credentials and reconciler scratch checks. Clients use authenticated API requests.
    subgraph Service["API service host"]
        Supervisor["One operator-owned supervisor"] --> Server["One API process plus Scribe assets"]
        Server --> Store[("Persistent SQLite")]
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

These are ownership boundaries, not a claim that multiple hosts are deployed.
Local first means API and execution host may be the same machine. The API does not
need checkout mappings or GitHub credentials. Hosting requires HTTPS, persistent
storage, authentication and backups; multi-user tenancy and multi-device handoff
remain separate work.

[Deployment tooling](deployment.md) provides foreground service entrypoints and a
database-adjacent OS lock owned by the Go child for `deploy run server`.
One supervisor owns each service. Reconciler scratch locking is independent.
Templates do not install a supervisor, launch sessions or deploy themselves. Adoption
on an existing installation is a reviewed service-owner operation preserving paths,
database, tokens, active writers and capacity; never initialize a replacement database
or restart another owner's services from a writer.
The [Windows API launcher](../phalanx/deployment.py) and native Go entrypoint normalize only their own inherited
background CPU priority to Normal before serving; the operator configures the existing
supervisor at Normal as well. This does not change writer capacity or other processes.

After an API restart, bindings, attempts, replies and outputs survive in SQLite.
After a Captain loss, existing writers and the reconciler continue; a keeper/fresh
Captain reconciles API, GitHub and native inventory. `shift.launch` prepares the worktree
and persists/replays a reservation; the Captain's native create and writer confirmation
are separate effects, not a transaction. Complete those three steps per item before
reserving another. After interruption, search fresh full inventory and verify the full
nonce in kickoff/metadata. Confirm a match, or replay the same reservation only after
proving absence and no in-flight native create. Inconclusive inventory/replay is an
explicit blocker. Scribe and Captain status show reservation age and the recovery
action without claiming native execution; the existing ten-minute alert notifies the
owner. No background launcher or timeout-based release is introduced.
Replace only the exact stopped
writer after preserving local work and accounting for external effects. An API HTTP 401
ends that writer's control access; inspect terminal state through an authorized
Captain/owner, not by manufacturing a new credential. Stale heartbeat/progress flags
alone never prove a process stopped. Follow [resume](resume.md) and [recovery](recovery.md).

Use the [service-owner adoption procedure](deployment.md#coordination-policy-adoption-boundary)
for code, schema and retained instructions; source merge is not installation evidence.

### Shipped code is not installation state

Scribe briefs are allowlisted from the existing request only on current-item/execution
detail reads. Owner-only display titles use the separate append-only `item_titles` table,
with their own revision fence and audit identity/time. They do not mutate work scope,
execution state/version, attempts or outputs. The insert invalidates board ETags, so
unchanged polls remain no-ops while actual title changes refresh normally. This source
needs the API, canonical schema and static assets installed before the route is available.
Only after deployment may an owner read the title revision, PUT the requested title
with a stable idempotency key and read back both metadata and the Scribe caption. Never
use queued-only goal Steering, stage interruption or direct database edits as a substitute.

The two writer limits are persisted in `dispatch_settings`: `max_building_writers` (Building,
initially five) and `max_writers` (Total, initially ten on new installs), editable as an atomic
pair by the owner. `writers.building` is the authoritative allocation; `building_requested_at`
persists rework waits and FIFO preference for eligible PR fixes. Registration/acquisition and
release run inside the same SQLite write transaction as writer/stage changes. Successful
self-review releases Building into publication; delivery fixes explicitly reacquire it.
`executions.handoff_head` fences the reviewed commit awaiting publication across restart.
A mismatched open head has a visible `head_drift` flag and board wait. GitHub merges remain
authoritative; ending/withdrawing/replacing the writer clears the handoff for recovery.
Counts, board waits and dispatch-overdue/backlog reporting use `dispatch`'s same state/helpers,
not stage-derived guesses or a second budget. Intents and waiting writers retain Total.
`shift launch` supplies no limit, and charters reject concurrency keys. Existing stores
preserve saved Total and conservative allocations under [reviewed adoption](deployment.md#existing-runtime-reviewed-adoption-not-a-rename).
Captain timing and succession are documented once in [the operating guide](direct-path.md#captain-shifts-and-handoff);
the [API reference](api.md#captain-workflow-reinforcement) specifies acknowledgement fields.
Likewise tokenless local-board actions require both shipped code and verified deployment:
explicit `PHALANX_LOCAL_BOARD=1`, a loopback-only listener, direct loopback peer and local
Host, with exact same-origin writes and no forwarding headers. Narrow `/operator/api/`
creation and canonical settings adapters share this authorization helper; `/v1` intake,
replies, settings and other writes retain their documented bearer roles. The server never
injects its owner credential into the browser. See [local-board setup](work-items.md#operator-work-board).
