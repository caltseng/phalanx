# Go server release procedure (local host, retired)

Historical record of the local package cutover and rollback used before production moved
to Cloud Run. Current upgrades follow [deployment](../deployment.md); package builds follow
the [server guide](../../server/README.md#build-a-package).

Source integration, package verification and synthetic checks are not deployment.
Apply [deployment authority and safeguards](../deployment.md#standing-authority-for-compatible-upgrades);
writers use disposable synthetic stores, not private configuration, credentials or data.

## Build and verify a server-only package

From a clean reviewed checkout, record `git rev-parse HEAD`. From `server`,
append to the prepared Go 1.27.4 checks prefix:

```text
go mod verify
go build -trimpath -buildvcs=false -ldflags "-X main.revision=<full-revision>" -o <outside-checkout>\phalanx-server.exe ./cmd/phalanx-server
```

`go mod verify` skips the [patched `golang.org/x/sys` copy](../../server/third_party/README.md);
`go test ./internal/syscallsafety` checks it against the upstream release.
Repeat the build outside the checkout and compare SHA-256. From the repository
root, append to the prepared Python checks prefix:

```text
server\package.py --binary <outside-checkout>\phalanx-server.exe --output <new-outside-checkout-directory>
server\release.py --package <package.zip> --output <new-outside-checkout-evidence-directory>
```

On POSIX, omit `.exe` and use native separators. Repeatability requires the same
compiler, modules, flags and target. Packaging requires an immutable revision,
supported build identity and unchanged release sources. The ZIP contains
binary/assets, this guide, modules, client/admin lockfile and checksums, never
databases, configuration or credentials.

`release.py` verifies inventory, checksums and identity, then runs bootstrap,
deployment, Go-contract and operator-web regressions against the extracted binary.
Keep receipts/logs outside the checkout and record binary `--version`.
See [required CI coverage](../development.md#native-go-server).

## Rehearse and deploy through the existing service owner

1. Pin package/binary digests, exact-final-head independent non-author approval and
   green required CI. Privately inventory the installed package, overlays, schema/
   integrity, configuration/environment, credential locations, supervisor/owned tree,
   bindings/jobs/receipts and clients. Verify operator authority and exact
   stop/start/drain ownership; retire uncooperative launchers through their owner.
2. Take a fresh supported `server backup` to a new private destination. Validate it,
   then rehearse installed-Go -> candidate-Go -> previous-Go on a private disposable
   copy. Include candidate-accepted writes, original-key replay, bindings/jobs/reports,
   roles/assets, unchanged schema and sole-instance exclusion. Isolate ports/tokens;
   grant no provider/native-launch authority. Verify current-data rollback and
   applicable load/threshold evidence before cutover.
3. Keep native sessions and reconciler running. Stop only the exact existing API
   through its owning supervisor and prove its listener/owned tree stopped. Preserve
   configuration, environment, credentials, data and supervisor ownership. Never
   initialize an existing database or start a second authoritative service.
4. Select the verified executable and sibling assets in the existing foreground launch:

   ```text
   python -P -m phalanx deploy run --config <existing-absolute-deployment.json> server --go-binary <absolute-package>\phalanx-server.exe
   ```

   `--go-binary` overrides saved `server.go_binary`, without rewriting config.
   Go requires an existing regular schema26/application-identified
   DELETE-journal database; it never initializes or migrates it.
   `--initialize-database` is forbidden for Go. See [server settings](../../server/README.md#operate).
5. Verify one intended API, owner/runner/current-writer continuity, versions,
   receipts/jobs/limits, Scribe URL/assets and fresh reconciler heartbeat. Reconcile
   caller loss using original keys/current state; never revive ended credentials.
   Keep receipts; notify the Captain.

## Current-data Go rollback

The same supervisor owns/stops the exact child tree. Graceful shutdown stops
admission, drains accepted HTTP operations and durable jobs, then releases the
database-adjacent OS lock. Caller disconnect does not cancel accepted work; forced
termination or unknown commits require original-key receipt/current-state reconciliation.

If a deployment gate fails, stop/drain the candidate through that supervisor and
select the verified previous Go executable and sibling assets with the same URL,
credentials, configuration and compatible **current** database. Verify candidate
writes, replay, bindings/jobs/reports, roles and reconciler continuity before resuming.
Never restore a pre-upgrade snapshot over accepted writes, downgrade/drop schema,
rehash/rekey or run two authoritative servers. If the previous
package cannot use evolved current data, leave the affected API safely stopped and
escalate the precise recovery decision with preserved evidence.
