"""Check whether a pinned PR comparison survives a forward move of its base."""

import argparse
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


def verify_base_advance(path, old_base: str, new_base: str, head: str) -> None:
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)
           for sha in (old_base, new_base, head)):
        raise ValueError("Expected full Git object IDs for the old base, new base and unchanged head")
    if git_text(path, "rev-parse", "--is-shallow-repository", error=ValueError).strip() != "false":
        raise ValueError("Complete Git history is needed to verify the base advance")

    ancestor = run_git(path, "--no-replace-objects", "merge-base", "--is-ancestor",
                       old_base, new_base, check=False, allowed_returncodes=(0, 1), error=ValueError)
    if ancestor.returncode:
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_base")
    parser.add_argument("new_base")
    parser.add_argument("head")
    args = parser.parse_args()
    try:
        verify_base_advance(None, args.old_base, args.new_base, args.head)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print("The pinned comparison is unchanged and the base advance has no overlapping paths.")


if __name__ == "__main__":
    main()
