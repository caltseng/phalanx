"""Direct worktree accounting and bounded, non-forced reclamation."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
import hashlib
import os
from pathlib import Path
import re
import stat
from time import monotonic

from .api_client import APIError, iter_executions, quote_segment
from .file_lock import lock
from .git import git_text, run_git
from .preview_budget import PreviewBudgetExceeded, remaining as remaining_preview_time, time_slice
from . import reclaim_fence as fence
from .transitions import item_branch
from .workspaces import WorkspaceError, WorkspaceManager, _git_lock


OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LOCAL_GIT_FLAGS = ("--no-lazy-fetch", "--no-replace-objects")
DEFAULT_RECLAIM_LIMIT = 20
MAX_RECLAIM_LIMIT = 50
MAX_EXACT_TARGETS = 10
WILDCARDS = frozenset("*?[]")
SIZE_SECONDS = 60
INSPECTION_SECONDS = 120
REGISTRATION_SECONDS = 180
LIFECYCLE_BLOCKER = "Execution is not completed or writer/session evidence is incomplete"
METADATA_BLOCKER = "Unclassified or inaccessible worktree Git metadata"
PRESERVATION_BLOCKER = "HEAD preservation could not be proven without updating refs"
# Phalanx's own root state files (prepared-checks cursor, launch observation, their locks and temporaries).
STATE_FILE_PREFIX = ".phalanx-"


class _RemovalError(WorkspaceError):
    pass


class _OriginUnavailable(WorkspaceError):
    pass


class ScopeRejected(WorkspaceError):
    """Raised before any removal when an exact target's scope cannot be established."""


def _exact_path(root, raw):
    """Return the one resolved direct worktree path named by ``raw``, or refuse it."""
    text = os.fspath(raw)
    if not text or text != text.strip() or WILDCARDS & set(text) or text.startswith("~"):
        raise ScopeRejected(f"Target must be one literal path without wildcards: {text!r}")
    path = Path(text)
    if not path.is_absolute():
        raise ScopeRejected(f"Target must be an absolute worktree path: {text!r}")
    if path == root or path.parent != root or path.name.startswith("."):
        raise ScopeRejected(f"Target is not a direct worktree under {root}: {text!r}")
    try:
        info = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ScopeRejected(f"Target does not exist or is inaccessible: {text!r}") from exc
    if (not stat.S_ISDIR(info.st_mode) or _redirected(info) or resolved != path
            or os.path.normcase(str(resolved)) != os.path.normcase(text) or path.is_mount()):
        raise ScopeRejected(f"Target is redirected, a mount, or not exactly its resolved directory: {text!r}")
    return path


def exact_targets(config, pairs):
    """Validate operator-selected ``(path, HEAD)`` pairs; any doubt refuses the whole operation."""
    root = Path(config["worktrees"]).resolve()
    if root.parent == root:
        raise ScopeRejected("The worktree root may not be a filesystem root")
    pairs = list(pairs or ())
    if not 1 <= len(pairs) <= MAX_EXACT_TARGETS:
        raise ScopeRejected(f"Name between 1 and {MAX_EXACT_TARGETS} exact targets")
    targets = {}
    for raw, head in pairs:
        if not isinstance(head, str) or not OID.fullmatch(head):
            raise ScopeRejected(f"Target HEAD must be a full lowercase commit ID: {raw!r}")
        path = _exact_path(root, raw)
        if path in targets:
            raise ScopeRejected(f"Target named more than once: {raw!r}")
        targets[path] = head
    return targets


def git(path, *args, stdin=None, timeout=None):
    return git_text(path, *LOCAL_GIT_FLAGS, *args, stdin=stdin, timeout=timeout, error=WorkspaceError)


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
    records = git(manager.checkout, "worktree", "list", "--porcelain", "-z", timeout=REGISTRATION_SECONDS)
    for index, record in enumerate(filter(None, records.split("\0\0"))):
        location, *fields = record.rstrip("\0").split("\0")
        if not location.startswith("worktree "):
            raise WorkspaceError("Unexpected Git worktree registration")
        yield index, Path(location[9:]), fields


def _entries(root, *, reject_nested_git=False):
    """Walk physical entries, without opening files or traversing redirects."""
    pending = [root]
    device = root.lstat().st_dev if os.name != "nt" else None
    while pending:
        parent = pending.pop()
        git_entries = set() if reject_nested_git else None
        with os.scandir(parent) as entries:
            for entry in entries:
                remaining_preview_time(0)
                info = entry.stat(follow_symlinks=False)
                path = Path(entry.path)
                if git_entries is not None:
                    name = entry.name.casefold()
                    if name in {"head", "objects", "refs", "reftable", "commondir"}:
                        git_entries.add(name)
                        if "head" in git_entries and len(git_entries) > 1:
                            raise WorkspaceError("Worktree contains a nested Git repository")
                redirected = _redirected(info) or (device is not None and info.st_dev != device)
                yield path, info, redirected
                if not redirected and stat.S_ISDIR(info.st_mode):
                    pending.append(path)


def _status_rows(api, repository):
    rows = defaultdict(list)
    for kind in ("open", "closed"):
        for row in iter_executions(api, kind, repository=repository):
            if (not isinstance(row, dict) or row.get("repository_id") != repository
                    or not all(isinstance(row.get(key), str) and row[key] for key in ("item_id", "id", "status"))
                    or not isinstance(row.get("writer"), (dict, type(None)))
                    or not isinstance(row.get("target_branch"), (str, type(None)))):
                raise WorkspaceError("Invalid execution inventory row")
            rows[row["item_id"]].append(row)
    return rows


def _remote_heads(manager):
    manager.verify_origin_transport()
    heads = {}
    for line in git(manager.checkout, "-c", "credential.interactive=false", "ls-remote", "--heads", "origin").splitlines():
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


def _storage_bytes(path, deadline, *, removing=False):
    total = 0
    device = path.lstat().st_dev
    for entry, info, redirect in _entries(path, reject_nested_git=removing):
        if monotonic() >= deadline:
            raise WorkspaceError("Storage scan time budget exhausted")
        if removing and (entry.name.casefold() == ".git" and entry.parent != path
                         or redirect and not (os.name != "nt" and stat.S_ISLNK(info.st_mode)
                                              and info.st_dev == device)
                         or not (redirect or stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise WorkspaceError("Worktree contains a nested checkout, mount, or unsupported file")
        if not redirect and stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


def _completed(execution):
    writer = execution.get("writer") or {}
    return (execution.get("status") == "completed" and writer.get("state") == "ended"
            and all(isinstance(writer.get(key), str) and writer[key]
                    for key in ("id", "ended_at", "session_id")))


def _branches(history, mapping):
    return {f"refs/heads/{execution.get('target_branch') or mapping['base_branch']}"
            for execution in history}


def _base_ancestors(manager, heads, bases):
    commits = {}
    for tip in {heads[base] for base in bases if base in heads}:
        try:
            commits[tip] = set(git(manager.checkout, "for-each-ref", f"--merged={tip}",
                                   "--format=%(objectname)", "refs/heads/").splitlines())
        except WorkspaceError:
            # A live remote tip may not exist locally. Never fetch into a user's clone.
            commits[tip] = set()
    return commits


def _root_check(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _redirected(info) or path.resolve(strict=True) != path or path.is_mount():
        raise WorkspaceError("Registered worktree is redirected or is not a directory")


def _metadata_text(path):
    info = path.lstat()
    if _redirected(info) or not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
        raise WorkspaceError("Worktree metadata pointer is not an ordinary file")
    return os.fsdecode(path.read_bytes()).rstrip("\r\n")


def _registered_admin(path, common, branch, gitfile=None):
    # Git's bulk registration listing supplies HEAD and branch; verify the local pointer and backlink.
    if gitfile is None:
        gitfile = _metadata_text(path / ".git")
    if not gitfile.startswith("gitdir: "):
        raise WorkspaceError("Worktree has no linked Git directory")
    admin = Path(os.path.abspath(path / gitfile.removeprefix("gitdir: ")))
    if admin.parent != common / "worktrees" or admin.resolve(strict=True) != admin:
        raise WorkspaceError("Linked Git directory is outside the verified repository")
    if (Path(os.path.abspath(admin / _metadata_text(admin / "gitdir"))) != path / ".git"
            or Path(os.path.abspath(admin / _metadata_text(admin / "commondir"))) != common
            or _metadata_text(admin / "HEAD") != f"ref: {branch}"):
        raise WorkspaceError("Worktree checkout identity changed")
    return admin


def _scan(api, config, charter, repositories, *, measure, preview_page=None):
    root = Path(config["worktrees"]).resolve()
    rows, contexts, errors, registered = [], {}, {}, set()
    inspection_budget = INSPECTION_SECONDS
    size_budget = SIZE_SECONDS
    for repository in sorted(charter["repositories"]):
        remaining_preview_time(0)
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
        except (WorkspaceError, OSError, ValueError):
            errors[repository] = "Local repository mapping could not be verified"
            continue
        try:
            records = list(_registrations(manager))
        except WorkspaceError as exc:
            errors[repository] = f"Git worktree registrations could not be read: {exc}"
            continue
        direct = [(index, path, fields) for index, path, fields in records if path.parent == root]
        if preview_page is not None:
            direct = preview_page(direct)
        if not direct:
            continue
        try:
            executions = _status_rows(api, repository)
            reservations = set(git(manager.checkout, "for-each-ref", "--format=%(refname)",
                                   "refs/phalanx/workspaces/").splitlines())
        except (APIError, WorkspaceError, KeyError, TypeError):
            errors[repository] = "Execution inventory unavailable or invalid"
            executions, reservations = {}, set()
        locations = {}
        suffixes = {path.name.rpartition("-")[2] for _, path, _ in direct} if preview_page else None
        for item, history in executions.items():
            remaining_preview_time(0)
            if suffixes is not None and item_branch(item).split("/")[1] not in suffixes:
                continue
            try:
                location, default_branch, reservation = manager.reserved_location(common, item)
            except (WorkspaceError, OSError):
                continue
            locations[location] = item, history, default_branch, reservation
        if preview_page is not None:
            executions = {item: history for item, history, _, _ in locations.values()}
        try:
            heads = _remote_heads(manager)
            grafts = _path_info(common / "info" / "grafts") is not None
        except WorkspaceError:
            errors.setdefault(repository, "Current origin history could not be verified")
            heads, grafts = {}, False
        bases = {ref for history in executions.values() for ref in _branches(history, mapping)}
        base_heads = _base_ancestors(manager, heads, bases) if not grafts else {}
        contexts[repository] = manager, common, mapping, executions, records
        registered.update(path for _, path, _ in direct)
        started = monotonic()
        size_deadline = started + size_budget
        inspection_deadline = started + inspection_budget

        def inspect(record):
            remaining_preview_time(0)
            index, path, fields = record
            branch = next((f[7:] for f in fields if f.startswith("branch ")), None)
            head = next((f[5:] for f in fields if f.startswith("HEAD ")), None)
            row = {"repository": repository, "path": str(path), "branch": branch, "head": head,
                   "item": None, "executions": [], "preservation": "unknown", "logical_bytes": None,
                   "tracked_cleanliness": "unknown", "historical_writer_sessions": "unknown",
                   "reclamation_blockers": []}
            blockers = row["reclamation_blockers"]
            if index == 0 or path == manager.checkout or any(
                    f.startswith(("locked", "prunable", "bare", "detached")) for f in fields):
                blockers.append("Primary, redirected, locked, detached or incomplete Git registration")
                return row
            if monotonic() >= inspection_deadline:
                blockers.append("Worktree inspection time budget exhausted")
                return row
            try:
                _root_check(path)
            except (OSError, WorkspaceError):
                blockers.append("Worktree path is missing, redirected or inaccessible")
                return row
            if measure:
                try:
                    if monotonic() >= size_deadline:
                        raise WorkspaceError("Storage scan time budget exhausted")
                    row["logical_bytes"] = _storage_bytes(path, size_deadline)
                except (OSError, WorkspaceError):
                    row["storage_measurement"] = "Unavailable within the inventory storage scan budget"
            match = locations.get(path)
            if match is None:
                blockers.append("No verified item identity")
                return row
            item, history, default_branch, reservation = match
            try:
                if not branch or not head or not OID.fullmatch(head) or reservation not in reservations:
                    raise WorkspaceError("Missing reservation or branch")
                admin = _registered_admin(path, common, branch)
            except (WorkspaceError, OSError):
                blockers.append("Worktree ownership or checkout identity could not be verified")
                return row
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
            if not all(map(_completed, history)):
                blockers.append(LIFECYCLE_BLOCKER)
            try:
                if git(path, "ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory", "-z"):
                    blockers.append("Git reports non-ignored untracked data")
            except WorkspaceError:
                blockers.append("Untracked data could not be checked")
            try:
                _check_admin(admin, common)
            except (WorkspaceError, OSError):
                blockers.append(METADATA_BLOCKER)
            tips = {heads[ref] for ref in _branches(history, mapping) if ref in heads}
            branch_tip = heads.get(branch)
            try:
                if grafts:
                    blockers.append("Local Git grafts make preservation evidence unreliable")
                elif (any(head == tip or head in base_heads[tip] for tip in tips)
                      or (branch_tip and _ancestor(manager.checkout, head, branch_tip))):
                    row["preservation"] = "head_reachable_from_current_origin"
                else:
                    blockers.append(PRESERVATION_BLOCKER)
            except WorkspaceError:
                blockers.append("HEAD preservation check failed")
            return row

        def inspect_scheduled(record):
            try:
                with time_slice(10):
                    row = inspect(record)
                    remaining_preview_time(0)
                    return row
            except PreviewBudgetExceeded:
                return {"repository": repository, "path": str(record[1]), "item": None,
                        "reclamation_blockers": ["Scheduled registration inspection timed out"]}

        with ThreadPoolExecutor(max_workers=8) as pool:
            tasks = [(copy_context(), record) for record in direct]
            check = inspect if preview_page is None else inspect_scheduled
            rows.extend(pool.map(lambda task: task[0].run(check, task[1]), tasks))
        elapsed = monotonic() - started
        inspection_budget -= elapsed
        size_budget -= elapsed
    unmapped = None
    if preview_page is None:
        try:
            remaining_preview_time(0)
            unmapped = sorted(str(path) for path in root.iterdir() if path not in registered
                              and not (path.name.startswith(STATE_FILE_PREFIX) and path.is_file()))
        except OSError:
            errors["worktree_root"] = "Worktree root could not be listed"
    return ({"worktree_root": str(root), "worktrees": rows, "unmapped_entries": unmapped, "errors": errors},
            contexts)


def inventory(api, config, charter, repositories):
    """Inventory is observational, not an authorization or an atomic lifecycle snapshot."""
    return _scan(api, config, charter, repositories, measure=True)[0]


def _check_admin(admin, common):
    info = _path_info(admin)
    if (info is None or _redirected(info) or admin != admin.resolve()
            or admin.parent != common / "worktrees"):
        raise WorkspaceError("Worktree Git metadata identity changed")
    directories = {Path("logs"), Path("refs")}
    files = {Path(name) for name in (
        "HEAD", "commondir", "gitdir", "index", "logs/HEAD", "ORIG_HEAD",
        "COMMIT_EDITMSG", "FETCH_HEAD", "REBASE_HEAD", "AUTO_MERGE",
        "phalanx-writer.json", "phalanx-writer-retired.json", "phalanx-writer.lock", "phalanx-kickoff.md",
        "phalanx-writer-kickoff.md",
    )}
    for entry, info, redirected in _entries(admin):
        relative = entry.relative_to(admin)
        if redirected or not (relative in directories and stat.S_ISDIR(info.st_mode)
                              or relative in files and stat.S_ISREG(info.st_mode)):
            raise WorkspaceError("Worktree has unclassified Git metadata")


def _check_current(api, row, history):
    try:
        current = api(f"/v1/operator/items/{quote_segment(row['item'])}")["item"]
        writer = current.get("writer") or {}
        same_execution = any(
            all(execution.get(key) == current.get(key)
                for key in ("id", "status", "target", "outcome", "target_branch"))
            and all(execution["writer"][key] == writer.get(key) for key in ("id", "session_id", "ended_at"))
            for execution in history)
        if (current["item_id"] == row["item"] and current["repository_id"] == row["repository"]
                and _completed(current) and same_execution):
            return
    except (APIError, AttributeError, KeyError, TypeError):
        pass
    raise WorkspaceError("Current completed execution and ended writer could not be reverified")


def _reflog_commits(admin, head):
    commits = {head}
    for name in ("ORIG_HEAD", "REBASE_HEAD", "logs/HEAD"):
        path = admin / name
        if _path_info(path) is None:
            continue
        limit = 4 * 1024 * 1024 if name == "logs/HEAD" else 128
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise WorkspaceError("Worktree HEAD metadata exceeds the preservation check budget")
        values = []
        if name == "logs/HEAD":
            for line in data.splitlines():
                fields = line.split(b" ", 2)
                if len(fields) != 3:
                    raise WorkspaceError("Worktree HEAD reflog is invalid")
                values.extend(fields[:2])
        else:
            values.append(data.rstrip(b"\r\n"))
        for value in values:
            oid = value.decode("ascii", "replace")
            if not OID.fullmatch(oid):
                raise WorkspaceError("Worktree HEAD or reflog metadata is invalid")
            if oid.strip("0"):
                commits.add(oid)
    return commits


def _check_preserved(manager, common, admin, row, history, mapping, heads):
    if _path_info(common / "info" / "grafts") is not None:
        raise WorkspaceError("Local Git grafts make preservation evidence unreliable")
    tips = {heads[ref] for ref in _branches(history, mapping) | {row["branch"]} if ref in heads}
    tips = {tip for tip in tips if run_git(
        manager.checkout, *LOCAL_GIT_FLAGS, "cat-file", "-e", f"{tip}^{{commit}}",
        check=False, error=WorkspaceError).returncode == 0}
    commits = _reflog_commits(admin, row["head"])
    revs = "\n".join(sorted(commits) + [f"^{tip}" for tip in sorted(tips)]) + "\n"
    if not tips or git(manager.checkout, "rev-list", "--max-count=1", "--stdin", stdin=revs):
        raise WorkspaceError("Worktree HEAD or reflog contains commits not verified on current origin")


def _safe_status_flags(path):
    # Preserve raw content rather than running user-configured filter programs during deletion.
    result = run_git(path, "config", "--null", "--name-only", "--get-regexp",
                     r"^filter\..*\.(clean|process|required)$",
                     check=False, allowed_returncodes={0, 1}, error=WorkspaceError)
    flags = ["-c", "core.ignoreStat=false", "-c", "core.untrackedCache=false",
             "-c", "core.trustctime=true", "-c", "core.checkStat=default"]
    for key in sorted(set(result.stdout.decode("utf-8", errors="surrogateescape").split("\0")) - {""}):
        flags.extend(("-c", f"{key}={'false' if key.endswith('.required') else ''}"))
    return flags


def _reclaim_one(api, row, manager, common, mapping, history, records, *, apply):
    path, branch, reservation = manager.reserved_location(common, row["item"])
    if path != Path(row["path"]) or row["branch"] != f"refs/heads/{branch}":
        raise WorkspaceError("Worktree reservation changed")
    matches = [(index, location, fields) for index, location, fields in records
               if location == path or f"branch {row['branch']}" in fields]
    if (len(matches) != 1 or matches[0][0] == 0 or matches[0][1] != path
            or set(matches[0][2]) != {f"branch {row['branch']}", f"HEAD {row['head']}"}
            or any(other != path and other.is_relative_to(path) for _, other, _ in records)
            or reservation not in git(manager.checkout, "for-each-ref", "--format=%(refname)", reservation).splitlines()):
        raise WorkspaceError("Worktree registration, reservation or HEAD changed")
    _root_check(path)
    _registered_admin(path, common, row["branch"])
    admin, head = manager.worktree_identity(path, branch, common, git_flags=LOCAL_GIT_FLAGS)
    if head != row["head"]:
        raise WorkspaceError("Worktree HEAD changed")
    _check_admin(admin, common)
    launch_lock = admin / "phalanx-writer.lock"
    if _path_info(launch_lock) is not None:
        try:
            with launch_lock.open("r+b") as handle:
                lock(handle)
        except OSError as exc:
            raise WorkspaceError("Local writer launch lock is busy or unavailable") from exc
    index = git(path, "ls-files", "-v", "--stage", "-z")
    if any(not re.match(r"H (?:100644|100755|120000) [0-9a-f]+ 0\t", entry)
           for entry in index.split("\0") if entry):
        raise WorkspaceError("Git index has submodules, unresolved entries or flags that can hide local changes")
    flags = _safe_status_flags(path)
    if git(path, *flags, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        row["tracked_cleanliness"] = "not_verified_clean"
        raise WorkspaceError("Worktree has tracked changes or non-ignored untracked data")
    row["tracked_cleanliness"] = "clean"
    size = _storage_bytes(path, monotonic() + SIZE_SECONDS, removing=True)
    try:
        heads = _remote_heads(manager)
    except WorkspaceError as exc:
        raise _OriginUnavailable("Current origin heads could not be reverified") from exc
    _check_preserved(manager, common, admin, row, history, mapping, heads)
    _check_current(api, row, history)
    if git(path, "ls-files", "--others", "-z"):
        raise WorkspaceError("Worktree contains unclassified local files, including ignored files")
    if (_registered_admin(path, common, row["branch"]) != admin
            or git(path, "rev-parse", "--verify", "HEAD").strip() != head
            or git(path, *flags, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                   "--ignore-submodules=none")):
        raise WorkspaceError("Worktree identity or cleanliness changed during verification")
    if apply:
        _fenced_remove(api, row, manager, common, mapping, history, admin, flags)
    return size


def _admin_digests(admin):
    digests = {}
    for entry, info, redirected in _entries(admin):
        if redirected:
            raise WorkspaceError("Worktree has unclassified Git metadata")
        if stat.S_ISREG(info.st_mode):
            digests[entry.relative_to(admin).as_posix()] = hashlib.sha256(entry.read_bytes()).digest()
    return digests


def _ancestors(names):
    return {name.rsplit("/", depth)[0] for name in names for depth in range(1, name.count("/") + 1)}


def _verify_fenced(api, tree, row, manager, common, mapping, history, admin, quarantine):
    """Independently verify the held checkout; nothing else can open or change its entries."""
    files = {entry.name: entry for entry in tree.entries if not entry.directory}
    gitfile = files.pop(".git", None)
    if gitfile is None or any(name.rsplit("/", 1)[-1].casefold() == ".git" for name in files) or any(
            entry.directory and entry.name.rsplit("/", 1)[-1].casefold() == ".git" for entry in tree.entries):
        raise WorkspaceError("Fenced worktree Git pointer is missing or nested Git data is present")
    text = os.fsdecode(tree.read(gitfile)).rstrip("\r\n")
    if (_registered_admin(quarantine, common, row["branch"], text) != admin
            or git(admin, "--git-dir", str(admin), "rev-parse", "--verify", "HEAD^{commit}").strip() != row["head"]):
        raise WorkspaceError("Fenced worktree identity or HEAD changed")
    _check_admin(admin, common)
    algorithm = git(admin, "--git-dir", str(admin), "rev-parse", "--show-object-format").strip()
    if algorithm not in {"sha1", "sha256"}:
        raise WorkspaceError("Unsupported Git object format")
    expected, staged = {}, {}
    for record in filter(None, git(admin, "--git-dir", str(admin), "ls-files", "-v", "--stage", "-z").split("\0")):
        match = re.fullmatch(r"H (100644|100755|120000) ([0-9a-f]+) 0\t(.+)", record, re.S)
        if not match:
            raise WorkspaceError("Git index has submodules, unresolved entries or flags that can hide local changes")
        expected[match[3]] = match[2]
        staged[match[3]] = (match[1], match[2])
    committed = {}
    for record in filter(None, git(admin, "--git-dir", str(admin), "ls-tree", "-r", "--full-tree", "-z",
                                   "HEAD").split("\0")):
        match = re.fullmatch(r"(\d+) \w+ ([0-9a-f]+)\t(.+)", record, re.S)
        if not match:
            raise WorkspaceError("Fenced worktree HEAD tree could not be read")
        committed[match[3]] = (match[1], match[2])
    if staged != committed:
        # Moving a worktree skips Git's dirty-worktree refusal, so staged changes must block here.
        raise WorkspaceError("Fenced worktree index differs from HEAD")
    if set(files) != set(expected):
        raise WorkspaceError("Fenced worktree has files outside the Git index or is missing indexed files")
    if {entry.name for entry in tree.entries if entry.directory and entry.name} != _ancestors(expected):
        raise WorkspaceError("Fenced worktree has files outside the Git index or is missing indexed files")
    tree.verify_plain()
    for name, entry in files.items():
        if not fence.blob_matches(tree.read(entry), expected[name], algorithm):
            raise WorkspaceError("Fenced worktree content differs from the Git index")
    try:
        heads = _remote_heads(manager)
    except WorkspaceError as exc:
        raise WorkspaceError("Current origin heads could not be reverified") from exc
    _check_preserved(manager, common, admin, row, history, mapping, heads)
    _check_current(api, row, history)
    tree.recheck()


def _nested(source, target):
    # Git moves a worktree *into* a target that is an existing directory, so a target created
    # concurrently would receive the checkout beneath it instead of failing.
    return _path_info(target / source.name) is not None


def _unfence(manager, quarantine, path, flags):
    message = "Fenced worktree could not be returned to its exact path; it remains preserved in quarantine"
    if _path_info(path) is not None:
        raise _RemovalError(message)
    try:
        git(manager.checkout, *flags, "worktree", "move", str(quarantine), str(path), timeout=REGISTRATION_SECONDS)
    except WorkspaceError as exc:
        raise _RemovalError(message) from exc
    if _nested(quarantine, path):
        raise _RemovalError("Fenced worktree was moved beneath a path recreated during the fence; inspect it")


def _fenced_remove(api, row, manager, common, mapping, history, admin, flags):
    """Move the checkout off its exact path, hold every entry exclusively, reverify, then delete.

    The atomic move fails while any process has a handle or working directory inside the tree and
    vacates the exact path, so a restore there creates a new object this routine never touches.
    Holding the moved entries without sharing excludes every other client through deletion.
    """
    if not fence.SUPPORTED:
        raise WorkspaceError(fence.MISSING_CAPABILITY)
    path = Path(row["path"])
    quarantine = path.with_name(f".{path.name}.reclaiming")
    if _path_info(quarantine) is not None:
        raise WorkspaceError("A reclamation quarantine already exists; inspect and reconcile it first")
    try:
        git(manager.checkout, *flags, "worktree", "move", str(path), str(quarantine), timeout=REGISTRATION_SECONDS)
    except WorkspaceError as exc:
        if _path_info(quarantine) is None and _path_info(path) is not None:
            raise WorkspaceError("Worktree is in use or could not be fenced; left in place") from exc
        raise _RemovalError("Worktree fence move is incomplete; inspect before retrying") from exc
    if _nested(path, quarantine):
        raise _RemovalError("Worktree was moved beneath a quarantine created concurrently; inspect it")
    try:
        with fence.hold(quarantine) as tree:
            digests = _admin_digests(admin)
            _verify_fenced(api, tree, row, manager, common, mapping, history, admin, quarantine)
            with fence.hold(admin) as meta:
                held = {entry.name: hashlib.sha256(meta.read(entry)).digest()
                        for entry in meta.entries if not entry.directory}
                if held != digests:
                    raise WorkspaceError("Worktree Git metadata changed during fenced verification")
                meta.recheck()
                try:
                    tree.delete()
                    meta.delete()
                except fence.DeleteIncomplete as exc:
                    raise _RemovalError("Fenced removal is incomplete; inspect the quarantine before retrying") from exc
    except _RemovalError:
        raise
    except (OSError, WorkspaceError) as exc:
        _unfence(manager, quarantine, path, flags)
        if isinstance(exc, WorkspaceError):
            raise
        raise WorkspaceError(str(exc) if isinstance(exc, fence.FenceError)
                             else "Fenced worktree could not be verified") from exc
    if _path_info(quarantine) is not None or _path_info(admin) is not None:
        raise _RemovalError("Fenced removal left a path or registration behind")


def _prune_preview(manager):
    # Git prune has no path filter; removal already unregisters the selected worktree.
    preview = run_git(manager.checkout, *LOCAL_GIT_FLAGS, "worktree", "prune", "--dry-run",
                      "--verbose", "--expire=now", error=WorkspaceError, timeout=REGISTRATION_SECONDS)
    if preview.stdout or preview.stderr:
        return "Prune preview found other stale Git registrations; left unchanged"
    return "Prune preview found no stale Git registrations"


def reclaim(api, config, charter, repositories, *, limit=DEFAULT_RECLAIM_LIMIT, apply=False,
            targets=None, preview_page=None, defer_preview=None):
    """Preview candidates, or remove only operator-selected exact ``{path: HEAD}`` targets.

    A preview never authorizes removal: apply acts solely on ``targets`` named for this operation.
    """
    if not 1 <= limit <= MAX_RECLAIM_LIMIT:
        raise WorkspaceError(f"Reclamation batch limit must be between 1 and {MAX_RECLAIM_LIMIT}")
    if apply:
        if preview_page is not None:
            raise ScopeRejected("Scheduled preview cannot apply")
        if not targets or len(targets) > limit:
            raise ScopeRejected("Apply requires a bounded set of exact worktree path and HEAD pairs")
        targets = exact_targets(config, [(str(path), head) for path, head in targets.items()])
    elif targets:
        raise ScopeRejected("Exact targets are only accepted for an explicit apply")
    report, contexts = _scan(api, config, charter, repositories, measure=False, preview_page=preview_page)
    if apply:
        registered = {Path(row["path"]) for row in report["worktrees"]}
        unregistered = sorted(str(path) for path in targets if path not in registered)
        if unregistered:
            raise ScopeRejected(f"Targets are not registered direct worktrees of a mapped repository: {unregistered}")
    root = Path(report["worktree_root"])
    selected, remaining, prune, uncertain = [], [], {}, {}
    candidates = defaultdict(list)
    for row in report["worktrees"]:
        if apply and (not row["item"] or targets.get(Path(row["path"])) != row["head"]):
            row["reclamation_blockers"].append(
                "Not an exact target authorized for this operation at its verified item and HEAD"
                if Path(row["path"]) in targets else "Not selected for this operation")
        if row["reclamation_blockers"]:
            remaining.append(row)
        else:
            candidates[row["repository"]].append(row)
    attempts = 0
    hold = "Deferred after uncertain worktree removal; inspect the maintenance receipt"
    for repository, rows in candidates.items():
        manager, common, mapping, executions, records = contexts[repository]
        with ExitStack() as batch:
            try:
                if uncertain:
                    raise WorkspaceError(hold)
                if attempts >= limit:
                    raise WorkspaceError("Deferred by batch limit")
                if apply:
                    batch.enter_context(_git_lock(common))
                if manager.verify_checkout() != common:
                    raise WorkspaceError("Mapped Git directory changed")
                if apply:
                    records = list(_registrations(manager))
            except (OSError, WorkspaceError, PreviewBudgetExceeded) as exc:
                if isinstance(exc, PreviewBudgetExceeded) and defer_preview is not None:
                    defer_preview(rows[0]["path"])
                for row in rows:
                    row["reclamation_blockers"].append(str(exc))
                remaining.extend(rows)
                continue
            removed = False
            for index, row in enumerate(rows):
                started = False
                try:
                    if attempts >= limit:
                        raise WorkspaceError("Deferred by batch limit")
                    attempts += 1
                    args = api, row, manager, common, mapping, executions[row["item"]], records
                    if apply:
                        _exact_path(root, row["path"])
                    if preview_page is None:
                        size = _reclaim_one(*args, apply=apply)
                    else:
                        with time_slice(12):
                            started = True
                            size = _reclaim_one(*args, apply=False)
                            remaining_preview_time(0)
                except PreviewBudgetExceeded as exc:
                    if not started and defer_preview is not None:
                        defer_preview(row["path"])
                        for pending in rows[index:]:
                            pending["reclamation_blockers"].append(str(exc))
                        remaining.extend(rows[index:])
                        break
                    row["reclamation_blockers"].append("Scheduled detailed inspection timed out")
                    remaining.append(row)
                except _OriginUnavailable as exc:
                    for pending in rows[index:]:
                        pending["reclamation_blockers"].append(str(exc))
                        remaining.append(pending)
                    break
                except _RemovalError as exc:
                    uncertain[row["item"]] = row["head"]
                    row["reclamation_blockers"].append(str(exc))
                    remaining.append(row)
                    for pending in rows[index + 1:]:
                        pending["reclamation_blockers"].append(hold)
                        remaining.append(pending)
                    break
                except (OSError, WorkspaceError) as exc:
                    reason = str(exc) if isinstance(exc, WorkspaceError) else (
                        "Worktree storage or metadata could not be verified")
                    row["reclamation_blockers"].append(reason)
                    remaining.append(row)
                else:
                    selected.append({"repository": repository, "item": row["item"], "path": row["path"],
                                     "head": row["head"], "logical_bytes": size})
                    removed = apply
            if removed:
                try:
                    prune[repository] = _prune_preview(manager)
                except WorkspaceError:
                    prune[repository] = "Git worktree prune preview failed; inspect Git registrations"
    blockers = Counter(reason for row in remaining for reason in row["reclamation_blockers"])
    if report["unmapped_entries"]:
        blockers["Unmapped worktree root entries"] = len(report["unmapped_entries"])
    total = sum(row["logical_bytes"] for row in selected)
    return {"worktree_root": report["worktree_root"], "dry_run": not apply, "limit": limit,
            "targets": {str(path): head for path, head in (targets or {}).items()},
            "reclaimed_count": len(selected) if apply else 0, "reclaimed_bytes": total if apply else 0,
            "planned_count": len(selected) if not apply else 0, "planned_bytes": total if not apply else 0,
            "selected": selected, "remaining_blockers": dict(sorted(blockers.items())),
            "uncertain_removals": uncertain,
            "remaining_worktrees": remaining, "unmapped_entries": report["unmapped_entries"],
            "prune": prune, "errors": report["errors"]}


def scheduled_preview(api, config, charter, repositories, *, limit, cursor, checkpoint):
    """Claim a page before expensive reads; do not restart it after an interrupted wake."""
    names = sorted(charter["repositories"])
    repository_cursor, after = cursor or ("", "")
    ordered = [name for name in names if name >= repository_cursor]
    ordered += [name for name in names if name < repository_cursor]
    errors = {}
    for index, repository in enumerate(ordered):
        remaining_preview_time(0)
        next_repository = ordered[(index + 1) % len(ordered)]
        checkpoint(next_repository, "")
        claimed = []

        def page(records):
            nonlocal claimed
            lower_bound = after if repository == repository_cursor else ""
            ordered_records = sorted((record for record in records if str(record[1]) > lower_bound),
                                     key=lambda record: str(record[1]))
            claimed = ordered_records[:limit]
            if len(ordered_records) > limit:
                checkpoint(repository, str(claimed[-1][1]))
            return claimed

        def defer(path):
            paths = [str(record[1]) for record in claimed]
            index = paths.index(path)
            # Resume at the first unstarted check, but advance at least one registration.
            if index or len(paths) > 1:
                checkpoint(repository, paths[max(0, index - 1)])

        report = reclaim(api, config, {"repositories": [repository]}, repositories,
                         limit=limit, preview_page=page, defer_preview=defer)
        errors.update(report["errors"])
        if claimed:
            return {**report, "repository": repository, "errors": errors}
    report = reclaim(api, config, {"repositories": []}, repositories, limit=limit, preview_page=lambda _: [])
    return {**report, "errors": errors}
