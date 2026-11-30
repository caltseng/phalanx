"""Pure validation policy for normalized, adapter-supplied evidence."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints
from pydantic.dataclasses import dataclass as validated_dataclass

from phalanx.transitions import Revision

class GateState(StrEnum):
    SATISFIED = "satisfied"
    NOT_CONFIGURED = "not_configured"
    WAITING = "waiting"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class GateResult:
    state: GateState
    reasons: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


class PreOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"


@dataclass(frozen=True)
class PreCheck:
    name: str


class Phase(StrEnum):
    DRAFT = "draft"
    READY = "ready"


class CheckKind(StrEnum):
    CHECK_RUN = "check_run"
    STATUS = "status"


class CheckOutcome(StrEnum):
    PASSED = "passed"
    PENDING = "pending"
    FAILED = "failed"
    NEUTRAL = "neutral"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class PublishedCandidate:
    """Expected candidate and verified observation of the primary PR and target tip."""

    pr_url: str
    revision: Revision
    draft: bool
    candidate: str
    merge_sha: str | None = None


@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class RequiredCheck:
    name: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    kind: CheckKind
    app_id: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None
    use_merge_sha: Annotated[bool, Field(strict=True)] = False
    require_execution: Annotated[bool, Field(strict=True)] = False


@dataclass(frozen=True)
class PublishedEvidence:
    pr_url: str
    revision: Revision
    tested_sha: str
    phase: Phase
    name: str
    kind: CheckKind
    outcome: CheckOutcome
    app_id: int | None = None


def evaluate_published_checks(
    current: PublishedCandidate,
    phase: Phase,
    required: tuple[RequiredCheck, ...] | None,
    observations: Iterable[PublishedEvidence],
) -> GateResult:
    """Evaluate one phase against the verified PR identity, head, and base.

    Supply complete policy for this phase, including separate requirements
    when a check run and commit status share a required name. The adapter
    selects the authoritative head or correlated test merge SHA per check,
    and normalizes the latest observation per source.
    """
    if current.revision.head != current.candidate:
        return GateResult(GateState.BLOCKED, ("The primary PR head differs from the expected candidate",))
    if phase == Phase.READY and current.draft:
        return GateResult(GateState.WAITING, ("The PR is still a draft",))
    policy_result = _policy_result(required)
    if policy_result is not None:
        return policy_result

    matching: dict[tuple[str, CheckKind, str], list[PublishedEvidence]] = {}
    for result in observations:
        if (result.pr_url == current.pr_url and result.revision == current.revision
                and result.phase == phase):
            matching.setdefault((result.name, result.kind, result.tested_sha), []).append(result)

    problems = []
    skipped = []
    for check in required:
        label = f"{check.name} ({check.kind})"
        if check.app_id is not None:
            label += f" from app {check.app_id}"
        sha = current.merge_sha if check.use_merge_sha else current.revision.head
        results = matching.get((check.name, check.kind, sha), []) if sha else []
        results = [
            result for result in results
            if check.app_id is None or result.app_id == check.app_id
        ]
        if not results or any(result.outcome == CheckOutcome.PENDING for result in results):
            if not results and phase == Phase.DRAFT and not current.draft:
                skipped.append(label)
            else:
                reason = "is pending" if results else "has no result for the current revision"
                if not sha:
                    reason = "needs a verified test merge SHA"
                problems.append((GateState.WAITING, f"{label} {reason}"))
        if any(not _accepts(check, result.outcome) for result in results
               if result.outcome != CheckOutcome.PENDING):
            problems.append((GateState.FAILED, f"{label} did not pass"))

    result = _summarize(problems)
    return GateResult(result.state, result.reasons, tuple(skipped)) if skipped else result


def _accepts(check: RequiredCheck, outcome: CheckOutcome) -> bool:
    return outcome == CheckOutcome.PASSED or (
        check.kind == CheckKind.CHECK_RUN
        and not check.require_execution
        and outcome in (CheckOutcome.NEUTRAL, CheckOutcome.SKIPPED)
    )


def _policy_result(required: tuple | None) -> GateResult | None:
    if required is None:
        return GateResult(GateState.BLOCKED, ("Validation policy could not be verified",))
    if not required:
        return GateResult(GateState.NOT_CONFIGURED)
    return None


def _summarize(problems: list[tuple[GateState, str]]) -> GateResult:
    for state in (GateState.FAILED, GateState.BLOCKED, GateState.WAITING):
        if any(problem_state == state for problem_state, _ in problems):
            return GateResult(state, tuple(reason for _, reason in problems))
    return GateResult(GateState.SATISFIED)
