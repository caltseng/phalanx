"""Read-only direct worktree accounting and fenced, single-worktree reclamation."""

from collections import defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlencode

from .api_client import APIError
from .workspaces import WorkspaceError, WorkspaceManager, _git_lock, _remote_identity, git as workspace_git, run_git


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
    url = git(manager.checkout, "remote", "get-url", "origin").rstrip("\n")
    if _remote_identity(url, manager.checkout) != manager.expected_remote:
        raise WorkspaceError("Origin transport resolves to a different repository")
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
            common = manager._verify_checkout()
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
                location, _, _ = manager._location(common, item)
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
                   "reclamation_blockers": ["No exclusive runtime and launch retirement guard"]}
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
                expected, default_branch, reservation = manager._location(common, item)
                if not branch or reservation not in git(manager.checkout, "for-each-ref",
                                                        "--format=%(refname)", reservation).splitlines():
                    raise WorkspaceError("Missing reservation or branch")
                admin, current_head = manager._identity(
                    expected, branch.removeprefix("refs/heads/"), common, git_flags=LOCAL_GIT_FLAGS)
                if current_head != head:
                    raise WorkspaceError("Worktree HEAD changed during inventory")
            except (WorkspaceError, OSError):
                blockers.append("Worktree ownership or checkout identity could not be verified")
                continue
            row["item"] = item
            blockers.append("Only the latest writer per execution is projected; older sessions are unknown")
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


@dataclass(frozen=True)
class Retirement:
    item: str
    execution: str
    writer: str
    session: str
    head: str
    common: Path
    worktree: Path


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


def _check_removable(path, checkout, common, admin, head, tips):
    if run_git(path, *LOCAL_GIT_FLAGS, "diff-index", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
               head, "--", check=False, allowed_returncodes={0, 1}, error=WorkspaceError).returncode:
        raise WorkspaceError("Worktree has staged changes")
    index = git(path, "ls-files", "--stage", "-z")
    flags = git(path, "ls-files", "-v", "-z")
    if any(not entry.startswith("H ") for entry in flags.split("\0") if entry):
        raise WorkspaceError("Git index entries can hide local data")
    tracked = {}
    directories = set()
    for entry in filter(None, index.split("\0")):
        mode_oid_stage, _, name = entry.partition("\t")
        if not name or not re.fullmatch(r"100(?:644|755) [0-9a-f]+ 0", mode_oid_stage):
            raise WorkspaceError("Worktree has unsupported index entries")
        relative = Path(name)
        mode, oid, _ = mode_oid_stage.split()
        tracked[relative] = mode, oid
        directories.update(relative.parents)
    seen = set()
    files = tracked.keys() | {Path(".git")}
    for entry, info, redirected in _entries(path):
        relative = entry.relative_to(path)
        allowed = directories if stat.S_ISDIR(info.st_mode) else files
        if (redirected or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or relative not in allowed or relative in seen):
            raise WorkspaceError("Worktree has unexpected, untracked or ignored data")
        seen.add(relative)
        if relative in tracked:
            mode, oid = tracked[relative]
            attribute = git(path, "check-attr", "-z", "filter", "--", str(relative)).split("\0")
            if len(attribute) != 4 or attribute[2] not in {"unspecified", "unset"}:
                raise WorkspaceError("A checkout filter could run during Git removal")
            if ((os.name != "nt" and bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"))
                    or git(path, "hash-object", "--no-filters", "--", str(relative)).strip() != oid):
                raise WorkspaceError("Tracked file bytes or mode differ from the Git index")
    if not files <= seen:
        raise WorkspaceError("Worktree files are missing")
    _check_admin(admin, common)
    commits = {head}
    original = admin / "ORIG_HEAD"
    if original.exists():
        original_head = original.read_bytes().rstrip(b"\r\n").decode("ascii", "replace")
        if not OID.fullmatch(original_head):
            raise WorkspaceError("Worktree ORIG_HEAD is invalid")
        commits.add(original_head)
    reflog = admin / "logs" / "HEAD"
    if reflog.exists():
        with reflog.open("rb") as log:
            for line in log:
                fields = line.split(b" ", 2)
                if len(fields) != 3:
                    raise WorkspaceError("Worktree HEAD reflog is invalid")
                for oid in (field.decode("ascii", "replace") for field in fields[:2]):
                    if not OID.fullmatch(oid):
                        raise WorkspaceError("Worktree HEAD reflog is invalid")
                    if oid.strip("0"):
                        commits.add(oid)
    for commit in commits:
        if not any(_ancestor(checkout, commit, tip) for tip in tips):
            raise WorkspaceError("Worktree HEAD or reflog commits lack current origin preservation")


def reclaim(manager, retirement, hold_retirement, *, base_branch, observe_only=False):
    """Remove one worktree under a trusted, exclusive retirement guard; never force or prune.

    The guard must exclude native restoration, launch, repository maintenance and other
    access to the checkout/worktree from before it returns proof until exit. It must
    also rule out aliases/mounts and filesystem data outside regular entries. A status
    check or archive receipt is not a guard. There is no production adapter yet.
    Use observe_only to reconcile an interrupted command without repeating its effects.
    """
    with hold_retirement(retirement) as verified:
        if (not isinstance(retirement, Retirement) or verified != retirement
                or not all((retirement.item, retirement.execution, retirement.writer, retirement.session))
                or not OID.fullmatch(retirement.head)):
            raise WorkspaceError("Exclusive retirement proof is missing or does not match")
        common = manager._verify_checkout()
        path, branch, reservation = manager._location(common, retirement.item)
        if (retirement.common, retirement.worktree) != (common, path):
            raise WorkspaceError("Exclusive retirement proof belongs to a different local checkout")
        with _git_lock(common):
            if manager._verify_checkout() != common or manager._location(common, retirement.item)[0] != path:
                raise WorkspaceError("Retirement checkout identity changed")
            ref = f"refs/heads/{branch}"
            records = list(_registrations(manager))
            matches = [(index, location, fields) for index, location, fields in records
                       if location == path or f"branch {ref}" in fields]
            refs = git(manager.checkout, "for-each-ref", "--format=%(refname) %(objectname)",
                       ref, reservation)
            if f"{ref} {retirement.head}" not in refs.splitlines() or not any(
                    line.startswith(f"{reservation} ") for line in refs.splitlines()):
                raise WorkspaceError("Retirement branch, HEAD or reservation changed")
            info = _path_info(path)
            if not matches and info is None:
                return "absent"
            if (len(matches) != 1 or matches[0][0] == 0 or matches[0][1] != path
                    or path == manager.checkout
                    or set(matches[0][2]) != {f"branch {ref}", f"HEAD {retirement.head}"}
                    or any(other != path and other.is_relative_to(path) for _, other, _ in records)
                    or _path_info(common / "info" / "grafts") is not None):
                raise WorkspaceError("Git registration is unsafe or cleanup is incomplete; inspect before retry")
            if info is None or _redirected(info):
                raise WorkspaceError("Registered worktree is missing or redirected; inspect before retry")
            admin, current_head = manager._identity(path, branch, common, git_flags=LOCAL_GIT_FLAGS)
            if current_head != retirement.head:
                raise WorkspaceError("Worktree HEAD changed")
            if observe_only:
                return "present"
            remote = _remote_heads(manager)
            tips = {remote.get(ref), remote.get(f"refs/heads/{base_branch}")} - {None}
            _check_removable(path, manager.checkout, common, admin, retirement.head, tips)
            # check-attr prints identical values for literal driver names and these states.
            disable_ambiguous_filters = [arg for name in ("unspecified", "unset")
                                         for setting in ("clean=", "process=", "required=false")
                                         for arg in ("-c", f"filter.{name}.{setting}")]
            git(manager.checkout, *disable_ambiguous_filters, "worktree", "remove", "--", str(path))
            if _path_info(path) is not None or any(location == path for _, location, _ in _registrations(manager)):
                raise WorkspaceError("Worktree removal is incomplete; inspect before retry")
            return "removed"
