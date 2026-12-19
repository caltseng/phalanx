# Flaky tests

Phalanx keeps unrelated test failures from stalling PRs without weakening required checks.
The [flaky-tests prompt](../phalanx/prompts/flaky-tests.md) is the operating policy for
writers and Captains; this page describes detection and the quarantine convention that every
managed repository adopts.

## Signals and detection

- **Writer classification.** `phx work check-failure` diffs `--base...--head`, classifies the
  failing check as related or unrelated, and records the result and evidence with
  `work progress`. An unrelated failure adds a signal line, `flaky_test_signal {json}`, with
  `repository`, `check`, `test_id`, `run_urls`, `head`, optional `runner` and `quarantine_item`,
  and `flag`. While the check is red the same signal goes into the ready-delivery
  [external hold](writer-operations.md#delivery-blockers), so the PR stays held with its resume
  trigger until the test is quarantined on the base or the check passes.
- **Reconciler evidence.** Each pass, the reconciler reads every attempt of the required check
  runs on an open PR's head (reruns included). It records a fail-then-pass on one head and a
  failing latest attempt; after a failure it also reads the base tip's runs once per pass to see
  whether the same check fails there. It also reads writer signals from holds and progress notes.
  Evidence lives for 7 days in `flaky-ledger.json` in the reconciler's state directory.
- **Suspicion flag.** One stored `flaky_test_suspected_<hash>` flag exists per repository and
  test id. A fail-then-pass, a writer signal or a base failure makes a test suspect; a plain red
  check on a PR only adds evidence, since it may be that PR's own regression, and cancelled runs
  are not failures. Check-run evidence (`check:<name>`) joins the writer test ids signalled for
  that check, unless an open item already names the check-level flag. The reason lists the evidence and the
  open item whose goal names the flag, if any. The reconciler refreshes it as evidence changes
  and clears flags it raised once their evidence is older than 7 days. Flaky evidence reads never
  delay or fail an ordinary GitHub observation.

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

## Phalanx stabilization register

Item `246bc24c01c545689dac7d5c8827980f`. No test was quarantined. The two same-head
failures below identify job exits, not failing test cases. Both commands cover
protected behavior, so CI keeps requiring them through `Tests`.

| Check | Same-head evidence and failure signature | Suspected cause and stabilization |
| --- | --- | --- |
| Envelope probe (`ubuntu-latest`) | [`Run envelope probe once` exited 1](https://github.com/caltseng/phalanx/actions/runs/49714383089/job/153142616460), despite a completed report with `"violations": []`. `scenario_timeout: 600.0` was configuration, not a timeout. The [rerun passed](https://github.com/caltseng/phalanx/actions/runs/49714383089/job/153145732222) on `d9692a073c50cd0f90bda13ce2d6153abd7ad5ee`. | Suspect harness or runner exit reporting; no product invariant violation was observed and the cause is unconfirmed. Preserve the report, exit status, and teardown diagnostics together on failure. Keep the probe's authorization and safety assertions blocking. |
| Browser fixtures (`windows-latest`) | [`Run operator browser fixtures in headless Chrome` exited 1](https://github.com/caltseng/phalanx/actions/runs/49696491852/job/153082934728), but every logged board viewport and both the routes and create fixtures reported `PASS`. The [rerun passed](https://github.com/caltseng/phalanx/actions/runs/49696491852/job/153085940156) on `34b534299ea8adfdfbf391c462be3f0262fea5d7`. | Suspect harness teardown or runner exit reporting; no product assertion failure was observed and the cause is unconfirmed. Capture headless Chrome cleanup errors and the final fixture counts and exit status. Keep the routes and owner-authorization coverage blocking. |

`Tests` failed on [the Envelope run](https://github.com/caltseng/phalanx/actions/runs/49714383089/job/153145406469)
and [the Browser run](https://github.com/caltseng/phalanx/actions/runs/49696491852/job/153085756635)
because it correctly rejected a failed dependency; it is not a separate flake.
The cited [Deploy run](https://github.com/caltseng/phalanx/actions/runs/49187446260)
reported deployment not configured or paused on [attempt 1](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151314374863);
[attempt 2](https://github.com/caltseng/phalanx/actions/runs/49187446260/job/151327736416) deployed.
There was no failing deployment test to quarantine.
