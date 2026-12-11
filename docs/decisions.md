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
| 44 | Google sign-in serves browser users only; Captains, writers, reconciler and CLI keep bearer tokens. See [Google sign-in](google-sign-in.md) | Captain |
| 45 | Superseded by the shipped [Google sign-in](google-sign-in.md): signed stateless session cookies with owner and viewer roles | Captain |
| 46 | Superseded by the shipped [Google sign-in](google-sign-in.md); server-side session rows were not built | Captain |
| 47 | Architect Phalanx for many users, not only Caleb | Caleb |
| 48 | A workspace is the tenancy boundary with owner, member and viewer roles; Git credentials stay off the server | Captain |
| 49 | [DASHBOARD.md](../DASHBOARD.md) is the accepted dashboard design, delivered as PH-29 to PH-31 | Caleb |
| 51 | Finish, validate and polish v1 before multi-user or dashboard work; [ROADMAP.md](../ROADMAP.md) orders the stages | Caleb |
| 53 | v1 is polished when PH-V1b and PH-V1c pass with `main` CI green; fix only blocking findings first | Caleb |
| 57 | Build and accept PH-29 (D1) on the local server first; add sign-in when it is hosted | Caleb |
| 59 | The opt-in local board allows tokenless loopback reads and same-origin actions; see [configuration](configuration.md#environment-variables) | Caleb |
| 63 | Keep working until you really can't: one registered writer carries an item across runnable stages | Caleb |
| 67 | No migrations or backwards-compatibility machinery unless requested; never delete live data. See [AGENTS.md](../AGENTS.md) | Caleb |
| 68 | Phalanx adds visibility and coordination, never an extra permission gate; repository rules, trust and credentials stay the gates | Caleb |
| 69 | The Phalanx server and GitHub are the source of truth, GitHub winning on PR facts; no client-local state database | Caleb |
| 70 | Several Captains may run; they only coordinate, each execution has one writer, and Captains rotate through successors | Caleb |
| 71 | The direct-session defaults in [direct-sessions.md](direct-sessions.md#decisions), as amended by 89, 92 and 93 | Caleb |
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
| 87 | One-time PH-DS5 timing exception; the envelope pilot is in Git history | Captain, at the owner-operator's direction |
| 89 | Dispatch `max_writers` is the only workspace writer limit, owner-editable; charters cannot set one | Owner |
| 92 | Captains rotate after 24 elapsed hours and reinforce charter and workflow every 90 minutes | Caleb |
| 93 | Publication may precede merge gates; see the [merge decision](writer-operations.md#merge-decision-before-auto-merge) | Work-item requirement |
| 94 | Any qualified independent reviewer may approve; see the [worker prompt](../phalanx/prompts/worker.md#merge-decision-publication-and-delivery) | Work-item requirement; Captain |
| 95 | On Windows the API raises only its own inherited Idle or BelowNormal priority to Normal | Captain |
| 96 | API outages don't gate authorized writer work; see [control-plane outages](writer-operations.md#control-plane-outages) | Caleb |
| 97 | API outages never replace Captains; see the [Captain prompt](../phalanx/prompts/captain.md#shared-apicontrol-plane-outages) | Caleb |
| 98 | Go is the only HTTP server runtime; see the [server guide](../server/README.md) | Work-item requirement |
| 99 | SQLite stays the local default; production runs on Cloud Run with Cloud SQL PostgreSQL 17. See [storage](configuration.md#local-storage-modes) | Caleb |
| 100 | Measured progress on numeric targets that keeps safeguards is delivered; see the [worker prompt](../phalanx/prompts/worker.md#bounded-optimization-and-decisions) | Caleb |
| 101 | Idle Captain wakes back off 5, 10, 30, 60 then 120 minutes; see the [Captain prompt](../phalanx/prompts/captain.md#authority-and-shift-lifetime) | Caleb |
| 102 | Every `main` push deploys to Cloud Run after CI; see [deployment](deployment.md#automatic-cloud-run-deployment) | Caleb |
| 103 | The live Captain may file work through owner-authenticated intake; see the [intake prompt](../phalanx/prompts/intake.md) | Caleb |
| 104 | The named Go transport differences approved on 2026-11-27; see [approved transport differences](#approved-transport-differences) | Caleb |
| 105 | Superseded by 106. Phone dispatch uses a ChatGPT GPT Action whose Google access token grants only the intake role (create/read items, list repositories, inbox, owner replies) | Caleb |
| 106 | Phone dispatch uses a ChatGPT custom MCP plugin on `/mcp` instead of a GPT Action (OpenAI retires GPTs on 2026-12-11); its Google access token keeps only the intake role and the GPT Action schema is removed; see [ChatGPT dispatch](chatgpt-dispatch.md) | Caleb |
| 107 | Owner-only dispatch pauses scoped to a Captain runtime and optional account sit beside the global pause; they block only that scope's new pickup and registration, never running writers; see [scoped pauses](work-items.md#pause-dispatch-by-provider). Schema27/migration 006 add them through the explicit offline upgrade | Captain; owner requested scoped pauses and the explicit migration process |
| 108 | Provider quota/rate-limit exhaustion is a distinct stopped-session Captain withdrawal report (never a writer self-report), accepted only with a verbatim allowlisted provider signal; it requeues the attempt uncounted, pauses only the writer's runtime/account until the reported reset and ends the writer; see [provider exhaustion](work-items.md#report-provider-exhaustion). Schema28/migration 007 add the pause resume time through the explicit offline upgrade | Writer for item 9c2f; owner requested exhaustion requeue and the explicit migration process |
| 109 | Provider quota is recorded only from verified sources: Codex app-server `account/rateLimits/read` and Copilot SDK `account.getQuota`; the Copilot App and other runtimes report unavailable, never estimates. An owner remaining-quota threshold, off by default, applies and lifts only quota-owned scoped pauses; see [provider quota monitoring](usage.md#provider-quota-monitoring). Schema29/migration 008 add it through the explicit offline upgrade | Captain; owner requested quota monitoring and the explicit migration process |
| 110 | Additive schema changes stay rollback-safe: migrations declared additive are recorded in the PostgreSQL ledger (`schema_migrations.additive`) and SQLite `additive_upgrades`; tolerant builds keep serving such newer ledgers and still refuse unknown, undeclared or gapped ones; the deploy pipeline ships a candidate that only appends declared additive migrations past a tolerant serving build, gated by its health check against the migrated database; `migrate` reapplies runtime grants for `PHALANX_POSTGRES_RUNTIME_ROLE` and refuses to strand a runtime role. The first rollout ships a tolerant `5df2936` backport before migrating; see [additive migrations](../server/internal/postgres/README.md#additive-migrations) | Owner (option B: land the rollback-safe fix before deploying 006) |
| 111 | Earlier Captain compaction is advisory and observe-only by default. Preserve same-session recovery and require a supported native method and measured bounded canary before expanding; see [Captain context checkpoints](usage.md#captain-context-checkpoints). | Writer for item 37ee3f9b; owner requested guardrails and separate efficiency slices |

## Approved transport differences

Decision 104 (owner reply v12, execution `22f0004de8634d7b9aa8523aa3c62d77`) amends only
these exact conformance requests. P0/D0 is the pinned Python baseline.

| Exact case | P0/D0 | Approved native Go |
| --- | --- | --- |
| `duplicate-host` | HTTP/1.1 400, `Invalid HTTP request received.` | HTTP/1.1 400, `400 Bad Request` |
| `missing-host` | HTTP/1.1 400, same pinned text | HTTP/1.1 400, `400 Bad Request: missing required Host header` |
| `invalid-version` | HTTP/1.1 400, same pinned text | HTTP/1.1 400, `400 Bad Request` |
| `conflicting-content-length` | HTTP/1.1 400, same pinned text | HTTP/1.1 400, `400 Bad Request` |
| `invalid-header-name` | HTTP/1.1 400, same pinned text | HTTP/1.1 400, `400 Bad Request: invalid header name` |
| `invalid-method` | HTTP/1.1 400, same pinned text | HTTP/1.1 400, `400 Bad Request` |
| `invalid-percent-url` | HTTP/1.1 404, `application/json`, `{"detail":"Not Found"}` | HTTP/1.1 400, `text/plain; charset=utf-8`, `400 Bad Request` |
| `unsupported-transfer-encoding` | HTTP/1.1 400, pinned refusal text | HTTP/1.1 501, `Unsupported transfer encoding` |
| `http-1.0-without-host` (valid-transport choice) | HTTP/1.1 200, `Connection: close`, `{"status":"ok"}` | HTTP/1.0 200, no explicit Connection header, identical JSON |

The malformed cases reject before routing, auth or storage with `text/plain; charset=utf-8`,
`Connection: close`, an actual close and zero durable effects. The delivered server kept
P0/D0 HTTP/1.1 and `Connection: close` for every parsed HTTP/1.0 request, so the
valid-transport choice is approved but unused. Only generated Date/Server/length/chunking
differences are transport-only; every other wire, application, auth and durability contract
still binds.