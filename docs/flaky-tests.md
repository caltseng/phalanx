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

The 1920px operator-board collapsed-row staleness assertion runs in the standalone
**Quarantined browser fixtures** workflow on `windows-latest` so it cannot block CI or
deployment. The required CI workflow's **Browser fixtures** job still runs the rest of the scenario.
Follow-up Phalanx item `f5e1b6748e3340909068e3867b6e0b85--re-enable-the-quarantined-1920px-operato`
tracks removal after the fix merges and 20 consecutive fresh runs pass on that runner.

## Phalanx stabilization register

Item `246bc24c01c545689dac7d5c8827980f`. No test was quarantined. The two same-head
failures below cover protected behavior, so CI keeps requiring them through `Tests`.
Read historical logs by run and attempt (`gh run view <run-id> --attempt 1 --log`);
per-job log output can show the rerun instead.

| Check | Same-head evidence and failure signature | Suspected cause and stabilization |
| --- | --- | --- |
| Envelope probe (`ubuntu-latest`) | [Attempt 1](https://github.com/caltseng/phalanx/actions/runs/49714383089/attempts/1) reported six HTTP 503s outside simulated fault windows (two intake, three progress, one result), with SQLite read/write admission busy. `scenario_timeout: 600.0` was configuration, not the failure. [Attempt 2](https://github.com/caltseng/phalanx/actions/runs/49714383089/attempts/2) passed on the same head. | Observed product-side admission contention under probe load; investigate admission wait times around restart/outage boundaries and verify fault-window timing. Keep the probe's failure, authorization, and safety assertions blocking. |
| `operator-routes-fixture.html` at 800px (`windows-latest`) | [Attempt 1](https://github.com/caltseng/phalanx/actions/runs/49696491852/attempts/1) timed out waiting for `.board-navigation` after session and execution requests. The create fixture passed. [Attempt 2](https://github.com/caltseng/phalanx/actions/runs/49696491852/attempts/2) passed on the same head. | Could be fixture timing or a product initialization stall. Instrument the transition from session and execution responses to navigation rendering. Preserve the fixture's blocking report-rendering and link-safety assertions, including rejection of credential-bearing links. |

`Tests` failed on [the Envelope run](https://github.com/caltseng/phalanx/actions/runs/49714383089/job/153145406469)
and [the Browser run](https://github.com/caltseng/phalanx/actions/runs/49696491852/job/153085756635)
because it correctly rejected a failed dependency; it is not a separate flake.
The cited [Deploy run](https://github.com/caltseng/phalanx/actions/runs/49187446260)
reported deployment not configured or paused on [attempt 1](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151314374863);
[attempt 2](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151327736416) deployed.
There was no failing deployment test to quarantine.
