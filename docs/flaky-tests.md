# Flaky tests

Phalanx keeps unrelated test failures from stalling PRs without weakening required checks.
The [flaky-tests prompt](../phalanx/prompts/flaky-tests.md) is the operating policy for
writers and Captains; this page describes detection and the quarantine convention that every
managed repository adopts.

## Signals and detection

- **Writer classification.** `phx work check-failure` diffs `--base...--head`, classifies the
  failing check as related or unrelated, and records the result and evidence with
  `work progress`, including the path count and whether the writer attested to completeness.
  Paths outside the diff count as unrelated evidence only with `--imports-complete`: the
  writer confirms that `--test-path` lists the failing test, all its fixtures and helpers,
  and all code they import in the worktree. Paths can be relative to the worktree root or
  absolute; multiple spellings of the same path count once. A partial list or a lone file
  (such as a test or check script) does not qualify. Any supplied path in the diff makes the
  failure related. A failure of the same test on the base or another PR within 7 days, or a
  passing same-head rerun, still counts as unrelated evidence when there is no overlap.
  An unrelated failure adds a signal line,
  `flaky_test_signal {json}`, with `repository`, `check`, `test_id`, `run_urls`, `head`, `flag`,
  `failed_at` (the actual failure timestamp), `failure_evidence` (test-specific log evidence),
  and optional `runner` and `quarantine_item`. While the check is red the same signal goes into
  the ready-delivery [external hold](writer-operations.md#delivery-blockers), so the PR stays
  held with its resume trigger until the test is quarantined on the base or the check passes.
- **Reconciler evidence.** A producer may publish a GitHub check run named `test: <id>`
  with output title `test failed: <id>` for a test assertion failure or `test passed: <id>`
  for a test that passed. It must use the corresponding `failure` or `success` conclusion.
  The reconciler checks the head SHA and completion timestamp. Do not publish these titles
  for skips, cancellations, or infrastructure failures. Suites without named check runs
  can use writer evidence from the exact job attempt. Evidence lives for 7 days in
  `flaky-ledger.json` in the reconciler's state directory.
- **Suspicion flag.** One stored `flaky_test_suspected_<hash>` flag exists per repository and
  test id. A fail-then-pass, a writer signal or a base failure makes a test suspect; a plain red
  test result on a PR only adds evidence, since it may be that PR's own regression.
  Aggregate check results never count toward a named test. The reason lists the evidence and
  the linked open item, if any. The flag clears when its evidence expires, when the writer
  records a no-change disposition, or when the reconciler observes two fresh passes for the
  test on distinct base commits containing a linked, verified merge, without an intervening
  attributed failure. This does not replace the stricter quarantine re-enable criteria below.
  Each pass with suspects searches only closed history within the evidence window for the
  flag prefix, then checks the exact flag in each candidate's goal. The search requires
  no saved cursor and still finds recent resolutions after a restart.
  Flaky evidence errors do not invalidate ordinary GitHub observations.

## Quarantine convention

Each managed repository adopts this convention with its first quarantine item:

1. **Marker.** Skip or mark the test with the framework's tracked mechanism and name the Phalanx
   item, for example a skip reason `quarantined: phalanx item <id>` or a `quarantine` tag that
   records the item ID. Never delete the test or loosen its assertions to quarantine it.
2. **Non-blocking job.** Blocking jobs exclude quarantined tests. A separate job that is not a
   required check (for example `continue-on-error: true`) runs only the quarantined tests on PRs
   and on pushes to the default branch, so evidence keeps accumulating.
3. **Registry.** `.github/quarantine.json` lists each quarantined test:

   ```json
   {"quarantined": [{"test": "tests/test_x.py::test_y", "item": "<Phalanx item ID>",
                     "date": "2026-12-16", "runners": ["ubuntu-latest"],
                     "reenable": "Root cause fixed; 20 consecutive fresh passes on each listed runner"}]}
   ```

   The marker and the registry entry change together in one PR that names the item.
4. **Re-enable.** Remove the marker and the entry only after the root-cause fix has merged and
   the test has passed at least 20 consecutive fresh runs (new runs, not reruns of one attempt),
   including each runner class it failed on. Link that evidence in the re-enabling PR.

`phalanx.flaky.validate_registry` checks the registry's shape; Phalanx validates its own
registry in its tests.

In Phalanx, manually dispatch **Quarantine soak** on `main` for fresh streak evidence.
Rerunning an existing workflow run does not count. Nothing is quarantined now.

The whole `operator-routes-fixture.html` (800px) check was quarantined on 2027-01-01, because
its failure stopped the page before any assertion ran (item
`adc5239c8a194334979c09074ee525e7--quarantine-and-root-cause-the-flaky-oper`). It is
[re-enabled](#re-enabled-2027-01-02) with the fix below. It failed when the page lost a script: two in
[the first job](https://github.com/caltseng/phalanx/actions/runs/53196243896/job/164732806802) and
`operator-rows.js` in
[a later one](https://github.com/caltseng/phalanx/actions/runs/53254349696/job/164918685486), after the
fixture server's listen backlog had been raised from 5 to 128.

Sampling the same script requests through that server on `windows-latest`, with nothing injected,
reproduced the loss of single scripts. Chrome's network log shows the
[loopback connect failing immediately](https://github.com/caltseng/phalanx/actions/runs/53257848473)
with `ERR_NO_BUFFER_SPACE`, so the server never saw the request. CI did not record the network error for
the two original failures. The runner now answers page requests over its DevTools connection, so
no page request opens a socket, and a failed check lists any request Chrome could not load.

### Shared soak on `main`

Phalanx's **Quarantine soak** workflow runs on `main` pushes, every two hours
at the top of an even UTC hour, and on manual dispatch to `main`. A batch runs all
registered quarantines on their named GitHub-hosted runner classes, ten fresh
replicas per class by default. Python matches blocking CI (3.12 on Windows,
3.14 on Linux and macOS); mismatched evidence does not count. Only the shared
workflow runs quarantine diagnostics. The soak does not gate CI, deployment, or PRs.

After verifying the fix merged, save the monitor as a JSON file outside the checkout:

```json
{
  "fix": "<full merge SHA on main>",
  "merged_at": "<RFC3339 merge timestamp>",
  "tests": [{ "test": "<exact registry ID>", "runner": "windows-latest" }],
  "required": 20
}
```

Enroll a new re-enable item, or rerun the same closed item when the owner has authorized it:

```powershell
phx intake REPOSITORY "Re-enable <test>" --quarantine-monitor monitor.json --key KEY
phx rerun ITEM_ID --quarantine-monitor monitor.json --execution EXECUTION_ID --version N
```

Both need the owner token. `required` defaults to 20. Intake must keep the default `checked_in`
target and `ready` publication mode, and always targets `main`. `rerun` keeps the item's target and
links a new execution to the closed one, whose history is unchanged. Take `--execution` and
`--version` from `phx inspect`; the server refuses a stale version or an open execution.
After a lost response, repeat the same pinned command to get the saved result.
The server validates the monitor, and the CLI lists each rejected field.

The enrolled item waits passively and takes no writer slot.
Do not assign a writer to watch the pipeline. The reconciler shares the same
batch evidence across items, checks the fix is an ancestor of the run's head,
and consumes first-attempt evidence in workflow order, waiting behind earlier
eligible runs still in progress. Every exact pass on a distinct runner replica
counts once. On completed runs, partial results count; missing results, skips,
and reruns do not. A completed run can be passed over if it has no usable
evidence; evidence that appears after a newer run is counted is not backfilled.
An attributed failure resets that pair and queues investigation;
if every pair reaches its threshold, the item queues removal of the quarantine.
The board lists the counters, last counted run, and next scheduled batch. After
24 hours without completion, `quarantine_soak_overdue` calls for checking the
shared workflow and its artifacts, not lifting the quarantine or assigning a monitor.

An investigation PR must leave the quarantine in place. When it merges, the
owner can use `phx rerun` on the closed investigation item with a monitor
pointing to that verified merge and reset counts. To migrate a held legacy item,
first verify that the writer has no outstanding effects and finish the ordinary
withdrawal and closure flow; then use `phx rerun` on that same item.
Preserve the prior execution history; do not copy counters from legacy jobs.

### Windows SQLite admission

The Python shard runner reads only entries with `"suite": "unittest"` and applies
runner-scoped tags to exact test IDs. Standalone browser fixtures are not selected
by Python shards. CI has no separate job for quarantined tests while there are none; a new
quarantine adds its non-blocking job back, and a browser fixture also adds its soak runner. The delivery-stop
and simultaneous-builds tests were quarantined on Windows from 2026-12-31 to 2027-01-01
after these failures, and [re-enabled](#re-enabled-2027-01-01) with the fix below.

| UTC failure (attempt 1) | What the job actually recorded |
| --- | --- |
| [2026-12-31 05:02:47, delivery PR](https://github.com/caltseng/phalanx/actions/runs/52904555058/job/163787122643) | The cancel subtest reached the post-withdrawal poll, but the GET returned `SQLite store busy waiting for read admission`; it had not read the execution state. |
| [2026-12-31 07:09:16, main `bcba0d74`](https://github.com/caltseng/phalanx/actions/runs/52920254898/job/163838366799) | The eight concurrent registrations yielded two 200s and six 503s in a 5.048-second test. The assertion did not print response bodies, so this is consistent with admission contention but does not establish the source of those six 503s. |

The SQLite gate serializes writes and prevents readers from starting during an admitted
write. It refuses a waiter after four seconds rather than waiting indefinitely. The
delivery poll overlaps background finalization; its error proves it timed out in the
in-process gate, not in a SQL query. The CI logs do not identify which transaction or
runner stall consumed that time. The delivery failure predates the Building reservations change, and the capacity
failure did not return evidence of a Building reservation regression.
The raw HTTP test fixture previously treated a retryable refusal as a final business
outcome. These requests now opt in to the same single, one-second-delayed retry the CLI
uses for explicit store-busy responses, logging the reason. Registration keeps the same
nonce and body; the tests still require exactly five registrations, three capacity
conflicts, and the same stop/report/revocation outcomes. Unknown outcomes and a second
refusal still fail, and the server's admission and durability settings are unchanged.

### Windows Go maintenance pass

The [2026-12-31 Windows failure](https://github.com/caltseng/phalanx/actions/runs/52925292084/job/163855025372)
began at 07:44:28 UTC. At 07:45:44 UTC the first maintenance pass reported a
report finalization's `COMMIT` as unknown, with `context deadline exceeded`;
cleanup found no active transaction and discarded the connection. The test took
76.67 seconds including fixture setup. The relevant deadline is **one second per
unit**, not the one-minute context for the whole pass. The same test passed on
[an earlier Windows run](https://github.com/caltseng/phalanx/actions/runs/52920254898)
in 81.77 seconds, so total test duration does not establish which unit stalled.

The pinned SQLite driver can replace a statement's result with `ctx.Err()` if
cancellation races with completion. A subsequent rollback finding no transaction
cannot distinguish a completed commit from an already-aborted transaction.
The conservative unknown outcome and connection discard remain unchanged; the
incident does not show callback replay, lost data, or an unsafe connection reuse.

The test was quarantined on Windows from 2026-12-31 to 2027-01-01 and ran there without
competing Go packages. Runner contention is plausible, but the incident logs cannot
identify the underlying lock, flush, or scheduling delay.

The isolated [Windows soak](https://github.com/caltseng/phalanx/actions/runs/53047436890)
reproduced the same unknown-commit signature in one of ten replicas, after 11.45
seconds of setup and 3.05 seconds in the pass. The absence of a live transaction
still does not prove whether that particular report was committed. The local
maintenance pass now checks each report with a timed-out commit acknowledgement
in its existing final scan. It returns the original error if the report is still
due or the scan cannot establish its state. It does not replay a write, extend
either deadline, or change SQLite durability or the fenced wake path. The test is
[re-enabled](#re-enabled-2027-01-01) and runs again in the required Windows **Go foundation** job.
It failed there again on 2027-01-02; see the [commit-time fix](#windows-go-maintenance-commit-time).

### Re-enabled 2027-01-01

Consecutive exact `pass` results on `windows-latest`, one per fresh replica, from the
runner artifacts of first-attempt **Quarantine soak** runs on `main`. Counts run through
[soak run 36](https://github.com/caltseng/phalanx/actions/runs/53204533821); every completed
run had all ten replicas.

| Test | Fix | Counted from | Consecutive passes |
| --- | --- | --- | --- |
| `test_writer_delivery` delivery-stop test | [`5198c1f`](https://github.com/caltseng/phalanx/commit/5198c1f1cbd1a08e698eb35545f4133ee8a13040) | [run 1](https://github.com/caltseng/phalanx/actions/runs/52974279027) | 360 |
| `test_writers` simultaneous-builds capacity test | [`5198c1f`](https://github.com/caltseng/phalanx/commit/5198c1f1cbd1a08e698eb35545f4133ee8a13040) | [run 1](https://github.com/caltseng/phalanx/actions/runs/52974279027) | 360 |
| 1920px operator-board staleness assertion | [`63a8d26`](https://github.com/caltseng/phalanx/commit/63a8d268e407278ef886e39e7441da34f543d165) | [run 1](https://github.com/caltseng/phalanx/actions/runs/52974279027) | 360 |
| Go `TestMaintenancePassDrainsPagesUnderReportLoad` | [`9f25222`](https://github.com/caltseng/phalanx/commit/9f252229d67ae19dfa52367c22317ea4dfebe952) | [run 17](https://github.com/caltseng/phalanx/actions/runs/53051396354) | 200 |

Before `9f25222`, the Go test failed in five of 160 replicas, last in
[run 16](https://github.com/caltseng/phalanx/actions/runs/53047436890).

### Re-enabled 2027-01-02

`operator-routes-fixture.html` (800px) passed 20 consecutive fresh `windows-latest` replicas
after its fix, [`5bd9300`](https://github.com/caltseng/phalanx/commit/5bd930058c1fdeaa23040feb528f713d1542b3a7),
merged: ten in [soak run 67](https://github.com/caltseng/phalanx/actions/runs/53260597558) and ten in
[soak run 68](https://github.com/caltseng/phalanx/actions/runs/53261001352), all first attempts on `main`.

### Windows copied node.exe cleanup

`test_deployment.ChecksWrapperTest.test_native_checks_invoke_npm_with_the_node_that_was_probed`
was fixed without a quarantine (item `e1fc35dbb6b54f7c9ee6d27ffc38a957--fix-the-flaky-windows-node-exe-cleanup-f`).
Its assertions passed, but deleting its temporary copy of `node.exe` failed with
`PermissionError: [WinError 32]` on `windows-latest` in
[a main run](https://github.com/caltseng/phalanx/actions/runs/53056740031/job/164291746857) and
[a docs-only PR run](https://github.com/caltseng/phalanx/actions/runs/53203500812/job/164755803751).

Error 32 means another process had the file open. Deleting an executable that is still running
fails with error 5 instead, so this was not a leftover Node process. The holder is not
identified: a scan of the newly written executable is plausible, but the logs cannot show it,
and the old test did not fail in 224 consecutive repeats in
[a diagnostic job](https://github.com/caltseng/phalanx/actions/runs/53205902455/job/164763459170).

The test now runs the installed Node and npm, so it has no copied executable to delete. An
empty `node.exe` first on `PATH` still proves that the checks use the Node beside npm. The new
version passed 40 consecutive repeats in the same diagnostic job.

### Windows Go upstream-timeout pass

`TestMaintenancePassMakesProgressAfterUpstreamTimeout` was fixed without a quarantine (item
`4785d65487964824b10cd336cb475eba--stop-the-go-test-testmaintenancepassmake`). It failed in
[a main run](https://github.com/caltseng/phalanx/actions/runs/53206806645/job/164766293525) with
the upstream job retained and the report stored, as intended, but the audit still pending.

The [runner artifact](https://github.com/caltseng/phalanx/actions/runs/53206806645)
`go-tests-windows-latest` holds the assertion (`1 1 1 <nil>`). The test's one-second pass
gave every unit 150 ms, including the healthy audit. The audit's own error was not logged, but a
200 ms stall added to its write reproduces the exact failure. Only the test is affected: an
audit that times out keeps its cursor and the pass returns an error for retry, and hosted
maintenance allows about four seconds per unit. The report-load failure above also came from
slow writes, but there a commit's outcome was unknown.

Each unit now gets two seconds, because the soak above saw single commits exceed one. The
stalled unit still waits out its whole budget, and the assertions are unchanged. A fake
clock (`testing/synctest`) is not suitable here: SQLite's Windows retries for briefly locked
files sleep through Go's clock, so they would be used up instantly.

### Windows Go maintenance commit time

`TestMaintenancePassDrainsPagesUnderReportLoad` failed again on 2027-01-02 in
[a PR run](https://github.com/caltseng/phalanx/actions/runs/53242854101/job/164881953405)
that did not change it, hours after it was re-enabled. Item
`8d47160cca1a4438ae7de6079af131d6--stop-testmaintenancepassdrainspagesunder` fixed it without
another quarantine. This time the upstream refresh's `COMMIT` ran past the test's one-second unit
budget. `9f25222` reconciles only report commits, so the pass correctly returned the error.

[A diagnostic run](https://github.com/caltseng/phalanx/actions/runs/53244851649) timed the test on
ten fresh Windows runners inside the full **Go foundation** load, with the budgets below:

| Measurement | Samples | Median | Maximum | Over 1 s |
| --- | --- | --- | --- | --- |
| SQLite `COMMIT`, including setup | 2,080 | 227 ms | 8,978 ms | 15 |
| Maintenance unit | 840 | 215 ms | 3,212 ms | 3, including an upstream refresh at 1,446 ms |
| Separate 4 KiB write and flush | 3,105 | 19 ms | 1,412 ms | 4 |
| Overshoot of a 10 ms sleep | 3,105 | 0 ms | 9 ms | 0 |

Plain flushes stalled while sleeps stayed on time, so the delay is in runner storage, not CPU
scheduling or SQLite locking. Two of the ten replicas had a unit over the old one-second budget.
The soak ran the test without competing Go packages, so its 250 passes did not cover this load.

Production does not use the failing path: only tests call `RunMaintenancePass`. Local SQLite
servers run background maintenance without a per-commit deadline. Hosted maintenance uses
PostgreSQL with about four seconds per unit; a timeout there returns 503 for a retry, and
refresh pages resume from their saved cursor.

Passes whose units should all succeed now use 30-second unit and five-minute pass limits, which
only catch hangs. The same change covers the unknown-commit and shutdown tests, which had the
same one-second budget. Assertions are unchanged, and all ten diagnostic replicas passed.

## Phalanx stabilization register

Item `246bc24c01c545689dac7d5c8827980f` quarantined no test. The two same-head failures below
cover protected behavior. CI requires the envelope probe through `Tests`, and the
routes fixture through **Browser fixtures**.
Read historical logs by run and attempt (`gh run view <run-id> --attempt 1 --log`);
per-job log output can show the rerun instead.

| Check | Same-head evidence and failure signature | Suspected cause and stabilization |
| --- | --- | --- |
| Envelope probe (`ubuntu-latest`) | [Attempt 1](https://github.com/caltseng/phalanx/actions/runs/49714383089/attempts/1) reported six HTTP 503s outside simulated fault windows (two intake, three progress, one result), with SQLite read/write admission busy. `scenario_timeout: 600.0` was configuration, not the failure. [Attempt 2](https://github.com/caltseng/phalanx/actions/runs/49714383089/attempts/2) passed on the same head. | Observed product-side admission contention under probe load; investigate admission wait times around restart/outage boundaries and verify fault-window timing. Keep the probe's failure, authorization, and safety assertions blocking. |
| `operator-routes-fixture.html` at 800px (`windows-latest`) | [Attempt 1](https://github.com/caltseng/phalanx/actions/runs/49696491852/attempts/1) timed out waiting for `.board-navigation` after session and execution requests. The create fixture passed. [Attempt 2](https://github.com/caltseng/phalanx/actions/runs/49696491852/attempts/2) passed on the same head. | Could be fixture timing or a product initialization stall. A script lost to a failed loopback connect (above) also fits, but the log cannot confirm it. Instrument the transition from session and execution responses to navigation rendering. Its report-rendering and link-safety assertions, including rejection of credential-bearing links, were quarantined with the fixture on 2027-01-01 and block again since 2027-01-02. |

`Tests` failed on [the Envelope run](https://github.com/caltseng/phalanx/actions/runs/49714383089/job/153145406469)
and [the Browser run](https://github.com/caltseng/phalanx/actions/runs/49696491852/job/153085756635)
because it correctly rejected a failed dependency; it is not a separate flake.
The cited [Deploy run](https://github.com/caltseng/phalanx/actions/runs/49187446260)
reported deployment not configured or paused on [attempt 1](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151314374863);
[attempt 2](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151327736416) deployed.
There was no failing deployment test to quarantine.
