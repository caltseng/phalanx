"""Read-only direct worktree accounting."""

from collections import defaultdict
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode

from .api_client import APIError
from .git import run_git
from .workspaces import WorkspaceError, WorkspaceManager, git as workspace_git


OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
TERMINAL = {"completed", "failed", "cancelled"}
LOCAL_GIT_FLAGS = ("--no-lazy-fetch", "--no-replace-objects")


def git(path, *args):
    return workspace_git(path, *LOCAL_GIT_FLAGS, *args)


def _redirected(info):
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _path_info(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceError("Cannot verify local path state") from exc


def _registrations(manager):
    records = git(manager.checkout, "worktree", "list", "--porcelain", "-z")
    for index, record in enumerate(filter(None, records.split("\0\0"))):
        location, *fields = record.rstrip("\0").split("\0")
        if not location.startswith("worktree "):
            raise WorkspaceError("Unexpected Git worktree registration")
        yield index, Path(location[9:]), fields


def _entries(root):
    """Walk physical entries, without opening files or traversing redirects."""
    pending = [root]
    device = root.lstat().st_dev if os.name != "nt" else None
    while pending:
        parent = pending.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                path = Path(entry.path)
                redirected = _redirected(info) or (device is not None and info.st_dev != device)
                yield path, info, redirected
                if not redirected and stat.S_ISDIR(info.st_mode):
                    pending.append(path)


def _status_rows(api, repository):
    rows = defaultdict(list)
    for kind in ("open", "closed"):
        query = {"kind": kind, "repository": repository, "limit": 100}
        seen = set()
        while True:
            page = api("/v1/operator/executions?" + urlencode(query))
            for row in page["items"]:
                if row["repository_id"] == repository:
                    rows[row["item_id"]].append(row)
            cursor = page["next_cursor"]
            if not cursor:
                break
            if cursor in seen:
                raise WorkspaceError("Execution inventory returned a repeated cursor")
            seen.add(cursor)
            query["cursor"] = cursor
    return rows


def _remote_heads(manager):
    manager.verify_origin_transport()
    heads = {}
    for line in git(manager.checkout, "ls-remote", "--heads", "origin").splitlines():
        oid, sep, ref = line.partition("\t")
        if not sep or not OID.fullmatch(oid) or not ref.startswith("refs/heads/") or ref in heads:
            raise WorkspaceError("Unexpected remote branch listing")
        heads[ref] = oid
    return heads


def _ancestor(path, commit, tip):
    if commit == tip:
        return True
    if run_git(path, *LOCAL_GIT_FLAGS, "cat-file", "-e", f"{tip}^{{commit}}",
               check=False, error=WorkspaceError).returncode:
        return False
    return run_git(path, *LOCAL_GIT_FLAGS, "merge-base", "--is-ancestor", commit, tip,
                   check=False, allowed_returncodes={0, 1}, error=WorkspaceError).returncode == 0


def inventory(api, config, charter, repositories):
    """Inventory is observational, not an authorization or an atomic lifecycle snapshot."""
    root = Path(config["worktrees"]).resolve()
    rows, errors, registered = [], {}, set()
    for repository in sorted(charter["repositories"]):
        if repository not in config["repositories"]:
            errors[repository] = "Repository has no local checkout mapping"
            continue
        mapping = config["repositories"][repository]
        if repository not in repositories:
            errors[repository] = "Repository is not registered"
            continue
        try:
            manager = WorkspaceManager(mapping["checkout"], repositories[repository], root)
            common = manager.verify_checkout()
            records = list(_registrations(manager))
        except (WorkspaceError, OSError, ValueError):
            errors[repository] = "Local repository or Git registrations could not be verified (requires Git --no-lazy-fetch)"
            continue
        direct = [(index, path, fields) for index, path, fields in records if path.parent == root]
        if not direct:
            continue
        try:
            executions = _status_rows(api, repository)
        except (APIError, WorkspaceError, KeyError, TypeError):
            errors[repository] = "Execution inventory unavailable or invalid"
            executions = {}
        # Derive names without resolving unrelated item paths. Each matched path is checked below.
        locations = {}
        for item, history in executions.items():
            try:
                location, _, _ = manager.reserved_location(common, item)
            except (WorkspaceError, OSError):
                continue
            locations[location] = item, history
        try:
            heads = _remote_heads(manager)
        except WorkspaceError:
            errors.setdefault(repository, "Current origin heads could not be verified")
            heads = {}
        for index, path, fields in direct:
            registered.add(path)
            branch = next((f[7:] for f in fields if f.startswith("branch ")), None)
            head = next((f[5:] for f in fields if f.startswith("HEAD ")), None)
            row = {"repository": repository, "path": str(path), "branch": branch, "head": head,
                   "item": None, "executions": [], "preservation": "unknown", "logical_bytes": None,
                   "tracked_cleanliness": "unknown", "historical_writer_sessions": "unknown",
                   "reclamation_blockers": []}
            rows.append(row)
            blockers = row["reclamation_blockers"]
            if index == 0 or path == manager.checkout or any(
                    f.startswith(("locked", "prunable", "bare", "detached")) for f in fields):
                blockers.append("Primary, redirected, locked, detached or incomplete Git registration")
                continue
            try:
                if path.resolve(strict=True) != path or _redirected(path.lstat()):
                    raise OSError("Redirected worktree root")
                row["logical_bytes"] = sum(info.st_size for _, info, redirect in _entries(path)
                                           if not redirect and stat.S_ISREG(info.st_mode))
            except OSError:
                blockers.append("Worktree storage could not be measured")
                continue
            match = locations.get(path)
            if match is None:
                blockers.append("No verified item identity")
                continue
            item, history = match
            try:
                expected, default_branch, reservation = manager.reserved_location(common, item)
                if not branch or reservation not in git(manager.checkout, "for-each-ref",
                                                        "--format=%(refname)", reservation).splitlines():
                    raise WorkspaceError("Missing reservation or branch")
                admin, current_head = manager.worktree_identity(
                    expected, branch.removeprefix("refs/heads/"), common, git_flags=LOCAL_GIT_FLAGS)
                if current_head != head:
                    raise WorkspaceError("Worktree HEAD changed during inventory")
            except (WorkspaceError, OSError):
                blockers.append("Worktree ownership or checkout identity could not be verified")
                continue
            row["item"] = item
            if branch != f"refs/heads/{default_branch}":
                blockers.append("Nonstandard branch needs separate delivery identity verification")
            for execution in history:
                writer = execution.get("writer") or {}
                row["executions"].append({
                    "id": execution["id"], "status": execution["status"],
                    "writer": writer.get("id"), "writer_state": writer.get("state"),
                    "writer_active": not bool(writer.get("ended_at")) if writer.get("id") else None,
                    "session": writer.get("session_id"), "runtime": writer.get("runtime"),
                    "session_availability": writer.get("session_availability"),
                })
            if any(e["status"] not in TERMINAL or e["writer_active"] is not False
                   or not e["session"] for e in row["executions"]):
                blockers.append("Execution is open or writer/session evidence is incomplete")
            try:
                if (git(path, "ls-files", "--others", "--exclude-standard", "-z")
                        or git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")):
                    blockers.append("Git reports untracked or ignored data")
            except WorkspaceError:
                blockers.append("Untracked or ignored data could not be checked")
            try:
                _check_admin(admin, common)
            except (WorkspaceError, OSError):
                blockers.append("Unclassified or inaccessible worktree Git metadata")
            bases = {e.get("target_branch") or mapping["base_branch"] for e in history}
            tips = {heads.get(ref) for ref in {branch} | {f"refs/heads/{base}" for base in bases}} - {None}
            try:
                if _path_info(common / "info" / "grafts") is not None:
                    blockers.append("Local Git grafts make preservation evidence unreliable")
                elif any(_ancestor(path, head, tip) for tip in tips):
                    row["preservation"] = "head_reachable_from_current_origin"
                else:
                    blockers.append("HEAD preservation could not be proven without updating refs")
            except WorkspaceError:
                blockers.append("HEAD preservation check failed")
    try:
        unmapped = sorted(str(path) for path in root.iterdir() if path not in registered)
    except OSError:
        errors["worktree_root"] = "Worktree root could not be listed"
        unmapped = None
    return {"worktree_root": str(root), "worktrees": rows, "unmapped_entries": unmapped, "errors": errors}


def _check_admin(admin, common):
    info = _path_info(admin)
    if (info is None or _redirected(info) or admin != admin.resolve()
            or admin.parent != common / "worktrees"):
        raise WorkspaceError("Worktree Git metadata identity changed")
    directories = {Path("logs"), Path("refs")}
    files = {Path(name) for name in ("HEAD", "commondir", "gitdir", "index", "logs/HEAD", "ORIG_HEAD")}
    for entry, info, redirected in _entries(admin):
        relative = entry.relative_to(admin)
        if redirected or not (relative in directories and stat.S_ISDIR(info.st_mode)
                              or relative in files and stat.S_ISREG(info.st_mode)):
            raise WorkspaceError("Worktree has unclassified Git metadata")
