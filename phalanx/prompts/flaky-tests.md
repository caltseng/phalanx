# Flaky tests

Canonical policy for failing required checks that may be unrelated to a PR's diff. The
[quarantine convention](../../docs/flaky-tests.md) defines markers, the registry, the
non-blocking job and re-enabling. Writers run `phx work` as their kickoff's work command.

## Writer: a required check failed

1. Inspect the exact job and attempt logs first. A cancelled job, a job that stopped before
   the test ran, or another test's failure is not evidence against the named test.
   After confirming that the named test failed, classify before debugging. Any one is
   evidence the failure is unrelated to your diff:
   - you verified the complete set of paths for the failing test, its fixtures and helpers,
     and all code they import, and none of those paths are in the diff;
   - the same test failed on the base branch or another PR within the last 7 days;
   - one diagnostic rerun on the same head passes.

   A diff that touches any supplied path makes the failure related.
2. You get at most one diagnostic rerun of the failed jobs on the same head
   (`gh run rerun <run-id> --failed`). Never rerun until it passes.
3. Record it: `phx work check-failure --repository <kickoff repository> --base origin/<base>
   --head <full SHA> --check <name> --test <test id> --run-url <attempt URL>
   --failed-at <RFC3339 failure timestamp> --failure-evidence "<test-specific log evidence>"`, adding every
   `--test-path`, `--recent-failure`, `--rerun` and `--runner` you know. Add `--imports-complete`
   only after verifying that the supplied paths cover the full set described above. A partial
   list, a lone test file, or a lone check script is not evidence that the failure is unrelated.
   Without that attestation, paths can show overlap but cannot establish that a failure is unrelated.
   The command posts the path count, whether you attested to completeness, and the
   classification and evidence as progress. When unrelated, it adds a structured flaky signal
   (repository, check, test id, run URLs, head, runner) that Phalanx deduplicates by
   repository and test id, and, while the check is red, holds delivery naming the quarantine
   item and resume trigger.
4. Related: fix it in this PR as usual.
5. Unrelated: don't debug it here. Stay held. Each delivery pass, look for the quarantine on
   the base (registry entry and marker) and the check's latest result. When the check passes,
   or after updating the branch to include the quarantine (a new head needs normal review),
   get the current execution version from `phx work status`, run
   `phx work wait --version <version> --clear` and continue under *Merge decision*.
   Re-run `phx work check-failure` with `--quarantine-item <id>` once the Captain names it.

Never merge with a red required check, bypass protections or make a check non-required.

## Captain: `flaky_test_suspected_*` flags

The reconciler keeps one flag per repository and exact test ID. It raises it on an attributed
fail-then-pass on one head, a writer signal, or an attributed base failure observed for the
same test within 7 days. Aggregate check conclusions are not test evidence.

- Unlinked (`required_flag_actions`): in this wake, without asking the owner, admit one quarantine-and-investigate item for that
  repository via `phx shift prompt intake`, with the flag kind in its goal, unless an open
  item already names it. First verify the original evidence and check for an existing fix.
  If the flake is real and unresolved, quarantine per the convention (adopting it if the
  repository hasn't), fix the root cause, then re-enable under its criteria. Use urgent
  priority while writers are held on it.
- Linked: the reconciler links the open item whose goal names the flag. Relay its ID to held
  writers so their holds name it.
- The flag clears after two verified passes on distinct base commits containing a linked fix
  with no intervening attributed failure, after a verified no-change disposition, or when
  evidence expires. Clearing the flag does not relax quarantine or merge requirements.

## Captain: shared quarantine soak

After the fix merges on `main`, write the verified merge SHA, merge time, and exact registry
test/runner pairs to a [monitor JSON file](../../docs/flaky-tests.md#shared-soak-on-main), then enroll:

- a new re-enable item: `phx intake <repository> "<goal>" --quarantine-monitor <file> --key <key>`;
- the same closed item, when the owner authorized its rerun: `phx rerun <item>
  --quarantine-monitor <file> --execution <inspected execution> --version <inspected version>`.

Passive monitors consume no writer slot. If the server
flags `quarantine_soak_overdue`, inspect the shared workflow and restore missing
evidence or dispatch one shared batch; do not dispatch work just to watch it.
Only pick up the item after the server queues re-enablement or investigation.
Investigation keeps the quarantine in place; arrange fresh writerless enrollment
after the corrected fix merges.

## Quarantine writer: close without a PR

If the named test did not fail in the cited attempts, use `not_flaky`. If the root cause was
already fixed, use `already_fixed`; identify the merged fix and cite fresh base runs showing
that the exact test passed. Inspect the actual logs, including the original job and attempt.
If the evidence is inconclusive, keep investigating rather than filing a no-change result.

From the current Development attempt, submit `phx work result --attempt <id> --file <json>` with
`outcome: "flaky_resolved"`, `flaky_flag` set to the exact flag in the goal,
`flaky_verdict` set to the applicable verdict, and `report_markdown` explaining the evidence
with same-repository Actions run links. Use the current version and attempt as normal.
The server records a report and clears the linked flag without creating a PR.
