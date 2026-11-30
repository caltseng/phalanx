# Go server release and operator rehearsal

**Source readiness is not deployment.** The packaged Go server is the only supported
HTTP runtime. Python clients, reconciler and offline admin remain supported; Python
HTTP and its differential conformance harness are retired. Rollback uses a verified
previous **Go** package on the same compatible current database, never a Python
server or an older data snapshot.

Apply [deployment authority and safeguards](deployment.md#standing-authority-for-compatible-upgrades).
Writers use disposable synthetic stores, not private configuration, credentials or
data. The existing service owner alone coordinates live backup, rehearsal, cutover
and rollback. Unknown compatibility, missing independent review, required CI or
ownership blocks cutover.

## Versioned server-only package

Use the prepared Go 1.27.4 checks environment; never replace the compiler to repair
a pin. From a clean reviewed checkout, record `git rev-parse HEAD`. From `server`,
append to that environment:

```text
go mod verify
go build -trimpath -buildvcs=false -ldflags "-X main.revision=<full-revision>" -o <outside-checkout>\phalanx-server.exe ./cmd/phalanx-server
```

Repeat the build to another outside-checkout file and compare SHA-256. From the
repository root, append to the prepared Python client/admin checks prefix:

```text
server\package.py --binary <outside-checkout>\phalanx-server.exe --output <new-outside-checkout-directory>
server\release.py --package <package.zip> --output <new-outside-checkout-evidence-directory>
```

POSIX packages omit `.exe`; use native path separators. `package.py` requires an
immutable local revision, supported build identity and unchanged release sources.
Canonical Git blob bytes avoid checkout line-ending conversions. The deterministic
ZIP contains the binary, Scribe assets, this guide, Go module graph, Python
client/admin lockfile and SHA-256 manifest. It contains no database, configuration,
credentials, discovery locator or client replacement. Verify the archive digest
and every extracted file; record binary `--version` separately from source merge.
Reproducibility requires the same compiler, module graph, flags and target.

`release.py` verifies the archive inventory, checksums and executable identity,
then runs the maintained bootstrap, deployment, Go-contract and operator-web
regressions against that extracted binary. These exercise synthetic current-data
restart, backup, roles, receipts/replay, engine selection and Scribe. Per-module
logs and a source/package-bound success receipt are saved outside the checkout.
It exports no historical source, installs no interpreter/dependencies and starts
no Python HTTP server. This is not a previous-version rollback or live-load certificate.

Native Go tests retain receipt fingerprints, exact replay, 422 `detail`/`loc`/`msg`,
roles, Scribe bytes, HTTP framing/header boundaries, admission/transaction faults,
drain and sole-instance locks. Cross-platform Go foundation tests, Unix races,
all Python client/admin shards, the envelope probe and Windows package/supervisor
rehearsal feed the required `Tests` aggregate. Windows supervisor proof runs only
on the isolated CI host, not a shared writer host. See
[development coverage](development.md#native-go-server).

Historical P0/D0 differential evidence remains in Git history and the
[compatibility archive](../server/COMPATIBILITY.md), not a runnable supported
Python fallback. There is no conformance lock, source export, golden regeneration
or historical CI dispatch mode. Retained native vectors live beside their Go tests.
Historical failures/unknowns are not retroactively cleared by this simpler pipeline.

## Existing service contract

`deploy run ... server` resolves `--engine`, saved `server.engine`, then Go.
It requires an absolute `--go-binary` or saved `server.go_binary` beside verified
assets. Missing packages and explicit Python selections fail, with no automatic
fallback or saved-config rewrite. Migrate an old Python installation explicitly;
the current package cannot launch it.

The server reads the existing `PHALANX_DB`, owner/runner credentials,
`PHALANX_HOME`, `PHALANX_LOCAL_BOARD` and `FORWARDED_ALLOW_IPS`. Go requires an
existing regular schema26/application-identified DELETE-journal database and
never initializes or migrates it. Only a new installation uses the offline
`python -m phalanx server initialize`, which refuses existing files.

The database-adjacent OS lock covers HTTP and durable background work.
Graceful shutdown stops admission, drains dispatched requests and durable jobs,
then releases ownership. Caller disconnect does not cancel accepted work.
Forced termination/unknown commit requires original-key receipt and current-state
reconciliation, not restoring an old database. No new request/drain deadline,
capacity override, service, watchdog or supervisor is introduced.

## Operator-only checklist

1. Pin source, package/binary digest, exact-final-head independent non-author
   approval and green required CI. Privately inventory actual installed package,
   overlays, schema/integrity, configuration/environment, credentials' locations,
   supervisor/owned tree, active bindings/jobs/receipts and client versions.
2. Verify service-owner authority and exact stop/start/drain ownership. Retire
   any uncooperative launcher through its owner; a lock file alone cannot fence it.
   Keep native sessions and reconciler running.
3. Take a fresh supported `server backup` to a new private destination and validate
   integrity/expected records. On a private disposable copy, rehearse the actual
   installed-Go -> candidate-Go -> previous-Go sequence. Include new accepted
   writes, original-key replay, active bindings/jobs/reports, unchanged schema,
   roles/assets and sole-instance exclusion. Isolate ports/tokens and grant no
   provider/native-launch authority. Do not begin cutover without a verified
   previous Go package that operates on the evolved current data.
4. Record runtime/load conditions and actual numbers for any applicable approved
   hard thresholds. Synthetic source checks are not a production SLO or permission
   to waive compatibility, durability, authority or fencing.
5. Stop only the exact existing API through its owning supervisor; prove its owned
   listener/tree stopped. Preserve configuration, environment, credentials, data
   and supervisor ownership. Never initialize a database or start a second service.
6. Explicitly select the verified package in the existing foreground launch:

   ```text
   python -P -m phalanx deploy run --config <existing-absolute-deployment.json> server --go-binary <absolute-package>\phalanx-server.exe
   ```

   The same supervisor owns/stops the exact child tree. The Go child holds the
   database lock. `--engine go` can explicitly override a saved Python selection;
   this does not rewrite configuration. `--initialize-database` is forbidden for Go.
7. Verify one intended API, owner/runner/current-writer continuity, versions,
   receipts/jobs/limits, Scribe URL/assets and fresh reconciler heartbeat.
   Reconcile caller loss by original keys. Record installed revision/readback
   separately; do not fabricate live work or revive ended credentials.
8. If a gate fails, follow the current-data rollback below. Record actual private
   rehearsal/cutover/rollback receipts and notify the Captain. Source merge,
   package build and synthetic PASS are not live-adoption receipts.

## Current-data Go rollback

Stop/drain only the candidate's exact tree through the existing supervisor.
Select the retained verified previous Go executable and sibling assets using
the same launch adapter, URL, credentials, configuration and compatible **current**
database. Verify candidate-accepted writes, original-key replay, bindings/jobs/reports,
roles and reconciler continuity before resuming.

Never restore a pre-upgrade backup over accepted writes, downgrade/drop schema,
rehash/rekey, run two authoritative servers or silently fall back to Python.
If the previous Go package cannot operate on evolved current data, leave the
affected API safely stopped and escalate the precise recovery decision with
preserved evidence. This guide grants no live deployment authority to writers.
