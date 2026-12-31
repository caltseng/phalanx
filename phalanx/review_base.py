"""Check PR review comparisons and whether a tested head includes the live base."""

import re

from .git import git_text, run_git


def _paths(output: str) -> set[str]:
    return set(output.split("\0")) - {""}


def _parents(paths: set[str]) -> set[str]:
    parents = set()
    for path in paths:
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            parents.add(path)
    return parents


def _require_complete_history(path, *shas: str) -> None:
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in shas):
        raise ValueError("Expected full Git object IDs for the base and head revisions")
    if git_text(path, "rev-parse", "--is-shallow-repository", error=ValueError).strip() != "false":
        raise ValueError("Complete Git history is needed to verify the base")


def _is_ancestor(path, ancestor: str, descendant: str) -> bool:
    return run_git(path, "--no-replace-objects", "merge-base", "--is-ancestor",
                   ancestor, descendant, check=False, allowed_returncodes=(0, 1),
                   error=ValueError).returncode == 0


def verify_integration_base(path, live_base: str, checked_head: str) -> None:
    """Check ancestry only; callers must separately verify CI on checked_head."""
    _require_complete_history(path, live_base, checked_head)
    if not _is_ancestor(path, live_base, checked_head):
        raise ValueError("The checked head does not include the live base; refresh and revalidate")


def verify_base_advance(path, old_base: str, new_base: str, head: str) -> None:
    """Check path disjointness for review, not integration."""
    _require_complete_history(path, old_base, new_base, head)
    if not _is_ancestor(path, old_base, new_base):
        raise ValueError("The base was rewritten; revalidate the comparison")
    old_forks = git_text(path, "--no-replace-objects", "merge-base", "--all", old_base, head,
                         error=ValueError).splitlines()
    new_forks = git_text(path, "--no-replace-objects", "merge-base", "--all", new_base, head,
                         error=ValueError).splitlines()
    if len(old_forks) != 1 or old_forks != new_forks:
        raise ValueError("The comparison's merge base changed or is ambiguous; revalidate the comparison")

    pr_paths = _paths(git_text(path, "--no-replace-objects", "diff", "--name-only", "-z",
                               "--no-renames", old_forks[0], head, "--", error=ValueError))
    # Inspect the whole incoming range, including edits later reverted and merge resolutions.
    base_paths = _paths(git_text(path, "--no-replace-objects", "log", "--format=", "--name-only",
                                 "-z", "--no-renames", "--diff-merges=first-parent",
                                 f"{old_base}..{new_base}", "--", error=ValueError))
    if (pr_paths & base_paths or pr_paths & _parents(base_paths) or base_paths & _parents(pr_paths)):
        raise ValueError("The base advance touches PR paths; revalidate the comparison")
