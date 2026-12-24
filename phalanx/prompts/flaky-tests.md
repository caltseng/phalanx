# Flaky tests

Canonical policy for failing required checks that may be unrelated to a PR's diff. The
[quarantine convention](../../docs/flaky-tests.md) defines markers, the registry, the
non-blocking job and re-enabling. Writers run `phx work` as their kickoff's work command.

## Writer: a required check failed

1. Classify before debugging. Any one is evidence the failure is unrelated to your diff:
   - you verified the complete set of paths for the failing test, its fixtures and helpers,
     and all code they import, and none of those paths are in the diff;
   - the same test failed on the base branch or another PR within the last 7 days;
   - one diagnostic rerun on the same head passes.

   A diff that touches any supplied path makes the failure related.
2. You get at most one diagnostic rerun of the failed jobs on the same head
   (`gh run rerun <run-id> --failed`). Never rerun until it passes.
3. Record it: `phx work check-failure --repository <kickoff repository> --base origin/<base>
   --head <full SHA> --check <name> --test <test id> --run-url <url>`, adding every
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

The reconciler keeps one flag per repository and test id (`check:<name>` when only check runs
are known; check-run evidence joins writer test ids for that check). It raises it on a
fail-then-pass on one head, a writer signal (two PRs reporting the same test share it), or the
same failure on the base tip within 7 days. The reason lists run evidence and
any linked quarantine item.

- Unlinked: without asking the owner, admit one quarantine-and-investigate item for that
  repository via `phx shift prompt intake`, with the flag kind in its goal, unless an open
  item already names it. Its criteria: quarantine per the convention (adopting it if the
  repository hasn't), find and fix the root cause, then re-enable under its criteria. Use
  urgent priority while writers are held on it.
- Linked: the reconciler links the open item whose goal names the flag. Relay its ID to held
  writers so their holds name it.
- The flag clears itself after 7 days without evidence. Don't clear it by hand while writers
  are held on it.
