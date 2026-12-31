---
name: pr-review
description: Review a Phalanx pull request at its exact head, putting simplicity and reliability first, then the rest of AGENTS.md, and decide merge, fix round, or follow-up. Use for every PR review or merge decision in this repository.
---

# Phalanx pull request review

Review every PR this way, including docs and tests. [AGENTS.md](../../../AGENTS.md) is the source of the principles; [SPEC.md](../../../SPEC.md), [STATE_MACHINE.md](../../../STATE_MACHINE.md), and [IMPLEMENTATION_PLAN.md](../../../IMPLEMENTATION_PLAN.md) are the contracts. Don't restate them in findings; cite them.

Pin the review start as a UTC instant before inspecting the comparison.

## Pin the exact comparison

Read `.base.repo.full_name`, `.base.ref`, `.base.sha`, and `.head.sha` together from `gh api repos/<owner>/<repo>/pulls/<n>`. From the base repository's remote, fetch `refs/heads/<base-ref>` and `refs/pull/<n>/head`. The fetched head must match `.head.sha`; otherwise refresh the PR metadata and fetch again. Do not fall back to `main`.

GitHub's `.base.sha` can lag the live base tip until the head is pushed again. If only the base
SHA differs, fetch the recorded base object and run the trusted
[base-advance comparison](../../../docs/writer-operations.md#target-branch-advances) from the
recorded base to the fetched tip. If it proves a disjoint forward advance, pin the fetched tip
and review `git diff <tip>...<head-sha>`. Any overlap, rewritten or non-ancestor base, changed
merge base, or unverifiable comparison is `INCONCLUSIVE`: report it so the writer re-syncs.
This comparison preserves review scope only; it does not revalidate checks or move the
writer's integration base pin.

Re-read the same fields before delivering findings or making a merge decision. Restart if
the head, base repository or base ref changes. If only the base SHA advances, fetch and verify
the new tip and follow [Target branch advances](../../../docs/writer-operations.md#target-branch-advances).
Do not update the PR branch merely to finish a review. Bind findings to the pinned comparison
and exact head.

Reviewer eligibility and approval reuse follow the worker's
[Merge decision](../../../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).

## What to check

Apply the [AGENTS.md](../../../AGENTS.md) priorities, simplicity and reliability first, and cite the principle each finding breaks.

Apply the [complexity-killer](../complexity-killer/SKILL.md) method at the pinned head, proportionate to the PR's scope. Fold supported findings into the output below; it adds no approval gate.

Apply its [migration and compatibility check](../complexity-killer/SKILL.md#migration-and-compatibility) only to touched or behaviorally affected paths. Use the pinned comparison to separate issues introduced or made obsolete by this PR from inherited cleanup. Report inherited cleanup as a follow-up, not a merge blocker.

## Scope and tests

- Match the PR to its IMPLEMENTATION_PLAN.md row, but expect no plan edits in feature PRs. Flag extra scope and acceptance claimed without evidence.
- Behavior changes need a few focused, deterministic tests that would fail without the change. Run the relevant Python modules with `python -m unittest discover -s tests -p test_x.py` (AGENTS.md), and `go -C server test ./...` for `server/` changes ([server/README.md](../../../server/README.md)). The full suite runs in CI.

## Decide

Rank findings by impact as **blocking** or **follow-up**. Skip style nits. Say explicitly when nothing blocks.

- **Merge** only under the worker's canonical [merge decision](../../../phalanx/prompts/worker.md#merge-decision-publication-and-delivery), applying its [outage protocol](../../../phalanx/prompts/worker.md#control-plane-outages) when needed. A review recommendation is evidence, not execution authority.
- **Fix round** otherwise: give file:line, the failure scenario, and the simplest fix direction. Prefer fixes that remove code or constraints over fixes that add them.
- **Bound it.** Apply [optimization and decisions](../../../phalanx/prompts/worker.md#bounded-optimization-and-decisions); pass follow-up plan updates to the Captain, not extra requirements to the writer.