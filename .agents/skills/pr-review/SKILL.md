---
name: pr-review
description: Review a Phalanx pull request at its exact head, putting simplicity and reliability first, then the rest of AGENTS.md, and decide merge, fix round, or follow-up. Use for every PR review or merge decision in this repository.
---

# Phalanx pull request review

Review every PR this way, including docs and tests. [AGENTS.md](../../../AGENTS.md) is the source of the principles; [SPEC.md](../../../SPEC.md), [STATE_MACHINE.md](../../../STATE_MACHINE.md), and [IMPLEMENTATION_PLAN.md](../../../IMPLEMENTATION_PLAN.md) are the contracts. Don't restate them in findings; cite them.

## Pin the exact head

Record the head SHA first and review only that commit (`git fetch origin pull/<n>/head`, `git diff origin/main...<sha>`). If the head moves, restart. Findings, CI evidence, and the merge decision all bind to that one SHA, and all required CI jobs must pass on it.

Reviewer eligibility and approval reuse follow the worker's
[Merge decision](../../../phalanx/prompts/worker.md#merge-decision-publication-and-delivery).

## What to check

Apply the [AGENTS.md](../../../AGENTS.md) priorities, simplicity and reliability first, and cite the principle each finding breaks.

Apply the [complexity-killer](../complexity-killer/SKILL.md) method at the pinned head, proportionate to the PR's scope. Fold supported findings into the output below; it adds no approval gate.

## Scope and tests

- Match the PR to its IMPLEMENTATION_PLAN.md row, but expect no plan edits in feature PRs. Flag extra scope and acceptance claimed without evidence.
- Behavior changes need a few focused, deterministic tests that would fail without the change. Run the relevant Python modules with `python -m unittest discover -s tests -p test_x.py` (AGENTS.md), and `go -C server test ./...` for `server/` changes ([server/README.md](../../../server/README.md)). The full suite runs in CI.

## Decide

Rank findings by impact as **blocking** or **follow-up**. Skip style nits. Say explicitly when nothing blocks.

- **Merge** only under the worker's canonical [merge decision](../../../phalanx/prompts/worker.md#merge-decision-publication-and-delivery), applying its [outage protocol](../../../phalanx/prompts/worker.md#control-plane-outages) when needed. A review recommendation is evidence, not execution authority.
- **Fix round** otherwise: give file:line, the failure scenario, and the simplest fix direction. Prefer fixes that remove code or constraints over fixes that add them.
- **Bound it.** Apply [optimization and decisions](../../../phalanx/prompts/worker.md#bounded-optimization-and-decisions); pass follow-up plan updates to the Captain, not extra requirements to the writer.