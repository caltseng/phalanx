"""Preservation checks and receipts for native Captain session cleanup."""

from pathlib import Path
import re
from urllib.parse import urlencode

from .api_client import quote_segment as _q
from .api_client import repository_remotes
from .github import github_repository
from .workspaces import WorkspaceError, WorkspaceManager, git, status as workspace_status


def archive_result(api, session_id, outcome, reason, reported_by):
    return api("/v1/session-archives", method="PUT", body={
        "session_id": session_id, "outcome": outcome, "reason": reason, "reported_by": reported_by})


def _completed_archive_revision(api, item, current, base, remote):
    """Bind branch flexibility to the current completed writer and its delivered observation."""
    execution = item["execution"]
    state = execution["state"]
    output = state.get("final_output") or {}
    writers = current["writers"]
    if (current["active"] or len(writers) != 1
            or writers[0]["item_id"] != item["id"]
            or writers[0]["execution_id"] != execution["id"] or not writers[0]["ended_at"]
            or state["status"] != "completed" or state["stage"] != "delivery"
            or state["target"] != "checked_in" or state.get("publication_mode") != "ready"
            or not output.get("merge_commit") or output.get("draft") is not False
            or not state.get("primary_pr") or output.get("url") != state["primary_pr"]):
        raise WorkspaceError("Cannot bind archive check to the current completed merged writer")
    repository = github_repository(remote)
    if not repository or not re.fullmatch(
            rf"https://github\.com/{re.escape(repository)}/pull/[1-9][0-9]*", output["url"], re.IGNORECASE):
        raise WorkspaceError("Delivered primary PR does not match the registered remote")
    observations = [event["details"]["pr"] for event in api(
        f"/v1/items/{_q(item['id'])}/executions/{_q(execution['id'])}/timeline")
        if event["event"] == "github_observation" and event["details"].get("pr")
        and event["details"]["pr"].get("url") == output["url"]]
    revision = output.get("revision") or {}
    pr = observations[-1] if observations else {}
    if (not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", output["merge_commit"])
            or not revision.get("head") or state.get("candidate") != revision["head"]
            or pr.get("head_sha") != revision["head"] or pr.get("base_sha") != revision.get("base")
            or pr.get("merged") is not True or pr.get("state") != "closed"
            or pr.get("merge_commit") != output["merge_commit"]
            or pr.get("base_ref") != base
            or not pr.get("head_ref")):
        raise WorkspaceError("Cannot verify the completed primary PR branch and delivered head")
    return pr["head_ref"], revision["head"], output["merge_commit"]


def _archive_local_revision(path):
    if workspace_status(path):
        raise WorkspaceError(f"Worktree has local changes or untracked files: {path}")
    entries = git(path, "ls-files", "-v", "-z")
    if any(not entry.startswith("H ") for entry in entries.split("\0") if entry):
        raise WorkspaceError(f"Index entries can hide local changes: {path}")
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir").strip())
    # Git can retain REBASE_HEAD after a successful rebase; its state directories are authoritative.
    if any((git_dir / name).exists() for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "rebase-merge", "rebase-apply", "sequencer", "BISECT_START")):
        raise WorkspaceError(f"Worktree has an in-progress Git operation: {path}")
    branch = git(path, "symbolic-ref", "--short", "HEAD").strip()
    git(path, "check-ref-format", f"refs/heads/{branch}")
    head = git(path, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}").strip()
    return branch, head


def _archive_preservation(path, fallback_branch, *, completed=None):
    revision = _archive_local_revision(path)
    branch = revision[0]
    branch_exists = git(path, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip()
    # A squash merge preserves the exact delivery without preserving its head ancestry.
    deleted_delivered_head = not branch_exists and completed is not None and revision == completed[:2]
    if not branch_exists:
        if not fallback_branch:
            raise WorkspaceError(f"Origin branch {branch} is absent; use --item to identify its base")
        branch = fallback_branch
        git(path, "check-ref-format", f"refs/heads/{branch}")
    ref = f"refs/remotes/origin/{branch}"
    git(path, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{ref}")
    if not deleted_delivered_head and git(
            path, "--no-replace-objects", "rev-list", revision[1], "--not", ref).strip():
        raise WorkspaceError(f"Worktree has commits not pushed to origin/{branch}: {path}")
    if completed is not None and (deleted_delivered_head or revision[1] != completed[1]):
        git(path, "check-ref-format", f"refs/heads/{fallback_branch}")
        target = f"refs/remotes/origin/{fallback_branch}"
        if target != ref:
            git(path, "fetch", "--quiet", "origin", f"+refs/heads/{fallback_branch}:{target}")
        if git(path, "--no-replace-objects", "rev-list", completed[2], "--not", target).strip():
            raise WorkspaceError("Completed merge is not preserved on the registered origin target")
    if _archive_local_revision(path) != revision:
        raise WorkspaceError("Worktree changed during archive preservation checks")


def archive_check(api, config, charter, session_id, reported_by, *, item_id=None, worktree=None,
                  no_worktree=False):
    """Check preservation only; the creator uses its runtime's tools to actually archive."""
    current = api("/v1/session-archives?" + urlencode({"session_id": session_id}))
    record = current["record"]
    if record and record["outcome"] in ("archived", "refused"):
        return {"can_archive": False, **record}
    if current["active"]:
        return {"can_archive": False, "reason": "The writer, Captain handoff or creator cleanup has not ended"}
    completed = None
    try:
        if current["writers"] and (not item_id or any(
                writer["item_id"] != item_id for writer in current["writers"])):
            raise WorkspaceError("Use the registered writer's --item for its archive check")
        if item_id:
            item = api(f"/v1/items/{_q(item_id)}")
            repository = item["repository_id"]
            if repository not in charter["repositories"]:
                raise WorkspaceError(f"Repository {repository} is outside the charter")
            if backfill := [row for row in current.get("usage_backfill", ()) if row["item_id"] == item_id]:
                return {"can_archive": False, "session_id": session_id, "usage_backfill": backfill,
                        "reason": "Missing final usage snapshot; submit observed or reasoned unavailable usage with phx shift usage"}
            mapping = config["repositories"][repository]
            remote = repository_remotes(api).get(repository)
            if remote is None:
                raise WorkspaceError(f"Repository {repository} is not registered")
            manager = WorkspaceManager(mapping["checkout"], remote, config["worktrees"])
            state = item["execution"]["state"]
            if state["status"] == "completed" and state["stage"] == "delivery" and state["target"] == "checked_in":
                base = item.get("target_branch") or mapping["base_branch"]
                completed = _completed_archive_revision(api, item, current, base, remote)
                workspace = manager.inspect_completed(
                    item_id, branch=completed[0], head=completed[1], merge_commit=completed[2])
            else:
                workspace = manager.inspect(item_id)
            worktree = workspace.path
        elif not worktree and not no_worktree:
            raise WorkspaceError("Identify the session's worktree, or explicitly pass --no-worktree")
        if worktree:
            path = Path(worktree)
            fallback = (item.get("target_branch") or mapping["base_branch"]) if item_id else None
            _archive_preservation(path, fallback, completed=completed)
    except WorkspaceError as error:
        record = archive_result(api, session_id, "blocked", str(error), reported_by)
        return {"can_archive": False, **record}
    return {"can_archive": True, "session_id": session_id,
            "reason": "Commits are preserved on origin and worktree is clean" if worktree else "No worktree to remove"}
