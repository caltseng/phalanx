"""Preservation checks and receipts for native Captain session cleanup."""

import hashlib
import json
from pathlib import Path
import re
from subprocess import TimeoutExpired
from time import sleep
from urllib.parse import urlencode

from .api_client import APIError, quote_segment as _q
from .api_client import repository_remotes
from .flag_actions import owner_cleanup_flag
from .github import github_repository
from .session_links import session_reference
from .workspaces import (WorkspaceError, WorkspaceManager, git, read_only_status, status as workspace_status,
                         symbolic_head, verify_registered_origin)


def archive_status(api, session_id):
    return api("/v1/session-archives?" + urlencode({"session_id": session_id}))


def archive_result(api, session_id, outcome, reason, reported_by):
    return api("/v1/session-archives", method="PUT", body={
        "session_id": session_id, "outcome": outcome, "reason": reason, "reported_by": reported_by})


def cleanup_handoff(api, captain_id):
    """Project durable handoff obligations without claiming native authority."""
    cursor = captain_id
    anchor = None
    seen = set()
    backlog = []
    while cursor and len(seen) < 10:
        if cursor in seen:
            raise WorkspaceError("Captain cleanup handoff lineage contains a cycle")
        captain = api(f"/v1/captains/{_q(cursor)}")
        if captain["id"] != cursor:
            raise WorkspaceError("Captain cleanup handoff lineage did not match the requested ID")
        seen.add(cursor)
        anchor = cursor
        if cursor != captain_id and (captain["cleanup_pending"] or captain["state"] != "ended"):
            ended = captain["state"] == "ended"
            backlog.append({
                "captain_id": cursor, "creator_session": captain["session_ref"],
                "pending": captain["cleanup_pending"], "ended_writers": captain["ended_writers"],
                "state": "native_authority_required" if ended else "predecessor_not_ended",
                "reason": ("Handoff does not transfer native archive authority. The native creator or an "
                           "owner-authorized native controller must act; otherwise the runtime needs a supported "
                           "creator/coordinator transfer or delegated exact-session archive capability."
                           if ended else "Predecessor has not ended; preserve its sessions and let it finish."),
            })
        cursor = captain["parent_id"]
    return {"predecessor_cleanup": backlog, "next_lineage_anchor": anchor if cursor else None}


def retirement_batch(api, captain_id, creator, inventory, *, runtime=None):
    """Select a read-only batch from fresh, native-verified writer inventory."""
    captain = api(f"/v1/captains/{_q(captain_id)}")
    creator_ref = session_reference(creator, runtime)
    if (captain["id"], captain["session_ref"], captain["state"]) != (captain_id, creator_ref, "ended"):
        raise WorkspaceError("Retirement cleanup requires the exact ended Captain")
    if not isinstance(inventory, list):
        raise WorkspaceError("Retirement inventory must be a list of verified native writer records")

    owned = {}
    seen = set()
    fields = ("session_id", "creator", "writer_id", "execution_id", "item_id")
    for row in inventory:
        if (not isinstance(row, dict)
                or any(not isinstance(row.get(key), str) or not row[key].strip() for key in fields)
                or any(key in row and (not isinstance(row[key], str) or not row[key].strip())
                       for key in ("blocked_reason", "changed_blocker_at"))):
            raise WorkspaceError("Retirement inventory needs exact session, creator, writer, execution and item IDs")
        session_id = row["session_id"]
        if session_id in seen:
            raise WorkspaceError(f"Duplicate native session in retirement inventory: {session_id}")
        seen.add(session_id)
        if row["creator"] == creator and session_reference(session_id, runtime) != creator_ref:
            owned[session_id] = row

    actions, held = [], {}
    window = [row["session_id"] for row in captain["ended_writers"]]
    # A full window of prior blockers can hide other owned writers; look up those exact sessions too.
    for session_id in dict.fromkeys((*window, *owned)):
        if session_id not in owned:
            continue
        row = owned[session_id]
        current = archive_status(api, session_id)
        record = current["record"]
        if record and record["outcome"] in ("archived", "refused"):
            continue
        writers = current["writers"]
        if (len(writers) != 1
                or any(writers[0][key] != row[source] for key, source in (
                    ("id", "writer_id"), ("execution_id", "execution_id"), ("item_id", "item_id")))):
            held[session_id] = "Exact writer binding could not be verified"
        elif current["active"] or not writers[0]["ended_at"]:
            held[session_id] = "Writer or Captain cleanup is still active"
        elif record and record["outcome"] == "blocked" and (
                record["reason"] == row.get("blocked_reason")
                or record["updated_at"] != row.get("changed_blocker_at")):
            held[session_id] = record["reason"]
        else:
            actions.append({key: row[key] for key in fields if key != "creator"} | {
                "blocked_reason": row.get("blocked_reason")})
            if len(actions) == 100:
                break
    return {"actions": actions, "held": held}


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
        raise WorkspaceError("Cannot bind archive check to the registered completed merged writer")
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


def _archive_local_revision(path, *, allow_detached=False, read_only=False):
    if (read_only_status(path) if read_only else workspace_status(path)):
        raise WorkspaceError(f"Worktree has local changes or untracked files: {path}")
    git_flags = ("--no-lazy-fetch",) if read_only else ()
    entries = git(path, *git_flags, "ls-files", "-v", "-z")
    if any(not entry.startswith("H ") for entry in entries.split("\0") if entry):
        raise WorkspaceError(f"Index entries can hide local changes: {path}")
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir").strip())
    # Git can retain REBASE_HEAD after a successful rebase; its state directories are authoritative.
    if any((git_dir / name).exists() for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "rebase-merge", "rebase-apply", "sequencer", "BISECT_START")):
        raise WorkspaceError(f"Worktree has an in-progress Git operation: {path}")
    ref = symbolic_head(path, "--no-recurse", allow_detached=allow_detached)
    branch = None
    if ref is not None:
        if not ref.startswith("refs/heads/"):
            raise WorkspaceError(f"Worktree HEAD does not point to a branch: {path}")
        git(path, "check-ref-format", ref)
        branch = ref.removeprefix("refs/heads/")
    head = git(path, *git_flags, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}").strip()
    return branch, head


def _archive_preservation(path, fallback_branch, *, completed=None, workspace=None, read_only=False):
    git_flags = ("--no-lazy-fetch",) if read_only else ()
    local_options = {"allow_detached": completed is not None, "read_only": read_only}

    def advertised_head(branch):
        return git(path, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip()

    def origin_revision(branch, advertisement=None):
        remote_ref = f"refs/heads/{branch}"
        git(path, "check-ref-format", remote_ref)
        if not read_only:
            tracking_ref = f"refs/remotes/origin/{branch}"
            git(path, "fetch", "--quiet", "origin", f"+{remote_ref}:{tracking_ref}")
            return tracking_ref
        if advertisement is None:
            advertisement = advertised_head(branch)
        if not advertisement:
            raise WorkspaceError(f"Origin branch {branch} is absent")
        oid, _, name = advertisement.partition("\t")
        if name != remote_ref or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid):
            raise WorkspaceError(f"Cannot verify the advertised origin/{branch} tip")
        return f"{oid}^{{commit}}"

    def unpreserved(commit, tip):
        return git(path, *git_flags, "--no-replace-objects", "rev-list", commit, "--not", tip).strip()

    revision = _archive_local_revision(path, **local_options)
    if read_only:
        grafts = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts").strip())
        try:
            grafts.stat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise WorkspaceError(f"Cannot check for local Git grafts: {error}") from error
        else:
            raise WorkspaceError("Local Git grafts make preservation evidence unreliable")
    if completed is not None:
        expected = (None if workspace.detached else workspace.branch, workspace.head)
        if revision != expected:
            raise WorkspaceError("Worktree changed before archive preservation checks")
    branch = completed[0] if completed is not None else revision[0]
    advertisement = advertised_head(branch)
    # A squash merge preserves the exact delivery without preserving its head ancestry.
    deleted_delivered_head = (not advertisement and completed is not None
                              and (branch, revision[1]) == completed[:2])
    if not advertisement:
        if not fallback_branch:
            raise WorkspaceError(f"Origin branch {branch} is absent; use --item to identify its base")
        branch = fallback_branch
        advertisement = None
    tip = origin_revision(branch, advertisement)
    if not deleted_delivered_head and unpreserved(revision[1], tip):
        raise WorkspaceError(f"Worktree has commits not pushed to origin/{branch}: {path}")
    if completed is not None and (deleted_delivered_head or revision[1] != completed[1]):
        target = tip if fallback_branch == branch else origin_revision(fallback_branch)
        if unpreserved(completed[2], target):
            raise WorkspaceError("Completed merge is not preserved on the registered origin target")
    if _archive_local_revision(path, **local_options) != revision:
        raise WorkspaceError("Worktree changed during archive preservation checks")


def archive_check(api, config, charter, session_id, reported_by, *, item_id=None, worktree=None,
                  no_worktree=False, read_only=False, native_archived=None, owner_review=False):
    """Check preservation only; the creator uses its runtime's tools to actually archive.

    Like launch, an item's eligibility comes from the server registry and this runner's checkout
    mapping; charter repository lists order work and never decide archival eligibility.
    """
    for delay in (1, 2, None):
        current = archive_status(api, session_id)
        record = current["record"]
        if record and record["outcome"] == "archived":
            return {"can_archive": False, **record}
        if native_archived:
            record = archive_result(api, session_id, "archived", native_archived, reported_by)
            return {"can_archive": False, **record}
        if record and record["outcome"] == "refused" and not owner_review:
            return {"can_archive": False, **record}
        if current["active"]:
            return {"can_archive": False, "reason": "The writer, Captain handoff or creator cleanup has not ended"}
        try:
            return _check_preservation(api, config, current, session_id, item_id, worktree, no_worktree,
                                       read_only, owner_review)
        except WorkspaceError as error:
            transient = (isinstance(error.__cause__, TimeoutExpired)
                         or str(error).startswith("Cannot acquire lock at "))
            if delay is not None and transient:
                sleep(delay)
                continue
            reason = f"Read-only preservation could not be proven without fetching: {error}" if read_only else str(error)
            record = (archive_result(api, session_id, "blocked", reason, reported_by)
                      if not owner_review else {"reason": reason})
            return {"can_archive": False, **record}


def _check_preservation(api, config, current, session_id, item_id, worktree, no_worktree,
                        read_only, owner_review):
    writers = current["writers"]
    if writers:
        if len(writers) != 1 or not writers[0]["ended_at"]:
            raise WorkspaceError("Cannot verify the exact retired writer binding")
        writer = writers[0]
        if worktree or no_worktree or (item_id and item_id != writer["item_id"]):
            raise WorkspaceError("Use the registered writer's --item for its archive check")
        item_id = writer["item_id"]
    completed = None
    workspace = None
    fallback = None
    if item_id:
        item_route = f"/v1/items/{_q(item_id)}"
        item = api(item_route)
        execution = item["execution"]
        historical = bool(writers and execution["id"] != writer["execution_id"])
        if historical:
            execution = next((row for row in api(f"{item_route}/executions")
                              if row["id"] == writer["execution_id"]), None)
            if execution is None:
                raise WorkspaceError("Cannot verify the registered writer's historical execution")
            item = {**item, "execution": execution}
        repository = item["repository_id"]
        remote = repository_remotes(api).get(repository)
        if remote is None:
            raise WorkspaceError(f"Repository {repository} is not registered")
        mapping = config["repositories"].get(repository)
        if not mapping or not mapping.get("checkout") or not mapping.get("base_branch"):
            raise WorkspaceError(f"Repository {repository} has no checkout mapping on this runner")
        manager = WorkspaceManager(mapping["checkout"], remote, config["worktrees"])
        fallback = item.get("target_branch") or mapping["base_branch"]
        state = execution["state"]
        if owner_review and (state["status"] not in ("completed", "failed", "cancelled")
                             or state.get("stopping")):
            raise WorkspaceError("The registered writer's execution is not terminal")
        if state["status"] == "completed" and state["stage"] == "delivery" and state["target"] == "checked_in":
            completed = _completed_archive_revision(api, item, current, fallback, remote)
            workspace = manager.inspect_completed(
                item_id, branch=completed[0], head=completed[1], merge_commit=completed[2], read_only=read_only)
        elif historical:
            raise WorkspaceError("Cannot verify the shared worktree against the historical writer's delivery")
        else:
            workspace = manager.inspect(item_id, read_only=read_only)
        worktree = workspace.path
    elif not worktree and not no_worktree:
        raise WorkspaceError("Identify the session's worktree, or explicitly pass --no-worktree")
    if worktree:
        if workspace is None:
            verify_registered_origin(Path(worktree), repository_remotes(api).values())
        _archive_preservation(Path(worktree), fallback, completed=completed, workspace=workspace, read_only=read_only)
    return {"can_archive": True, "session_id": session_id,
            "reason": "Commits are preserved on origin and worktree is clean" if worktree else "No worktree to remove",
            **({"worktree": str(worktree)} if worktree else {})}


def owner_cleanup_digest(api, config, charter, reported_by, inventory, *, previous_revision=None):
    """Combine current flags with exact native evidence; never archive a native session."""
    if not isinstance(inventory, list):
        raise WorkspaceError("Owner cleanup inventory must be a list")
    sessions = {}
    for row in inventory:
        if (not isinstance(row, dict) or not isinstance(row.get("session_id"), str)
                or not row["session_id"].strip() or row["session_id"] in sessions
                or row.get("state") not in ("archived", "eligible", "held")
                or not isinstance(row.get("evidence"), str) or not row["evidence"].strip()
                or ("no_worktree" in row and type(row["no_worktree"]) is not bool)
                or ("worktree" in row and (
                    not isinstance(row["worktree"], str) or not Path(row["worktree"]).is_absolute()))
                or (row.get("no_worktree") and row.get("worktree"))):
            raise WorkspaceError("Owner cleanup inventory needs distinct session IDs, native states and evidence")
        sessions[row["session_id"]] = row
    flags = api("/v1/flags")["flags"]
    eligible, held, reconciled = [], [], []
    orphan_ids = sorted({flag["session_id"] for flag in flags
                         if flag["kind"] == "orphan_session" and flag.get("session_id")})
    for session_id in orphan_ids:
        row = sessions.get(session_id)
        if row and row["state"] == "archived":
            try:
                result = archive_check(api, config, charter, session_id, reported_by,
                                       native_archived=row["evidence"])
            except APIError as error:
                if error.status != 409:
                    raise
                held.append({"session_id": session_id, "native_evidence": row["evidence"],
                             "reason": str(error)})
                continue
            if result.get("outcome") == "archived":
                reconciled.append(session_id)

    for flag in sorted(filter(owner_cleanup_flag, flags), key=lambda flag: flag["session_id"]):
        session_id = flag["session_id"]
        if session_id in reconciled or sessions.get(session_id, {}).get("state") == "archived":
            continue
        entry = {"session_id": session_id, "refusal": flag["reason"]}
        row = sessions.get(session_id)
        if not row:
            held.append({**entry, "reason": "Fresh exact native inspection is missing"})
            continue
        entry["native_evidence"] = row["evidence"]
        if row["state"] != "eligible" or row.get("open_pr") is not False:
            held.append({**entry, "reason": "Native inspection did not establish eligibility"})
            continue
        link = session_reference(session_id, config["runtime"])
        if link == session_id or row.get("session_url") != link:
            held.append({**entry, "reason": "Exact native session link is unavailable"})
            continue
        checked = archive_check(api, config, charter, session_id, reported_by,
                                worktree=row.get("worktree"), no_worktree=row.get("no_worktree", False),
                                read_only=bool(row.get("worktree") or config.get("workspace_read_only")),
                                owner_review=True)
        if checked.get("outcome") == "archived":
            reconciled.append(session_id)
        elif checked["can_archive"]:
            eligible.append({**entry, "session_url": link, "preservation": checked["reason"]})
        else:
            held.append({**entry, "reason": checked["reason"]})
    digest = {"eligible": eligible, "held": held}
    revision = hashlib.sha256(json.dumps(digest, sort_keys=True).encode()).hexdigest()
    changed = revision != previous_revision and (eligible or held or previous_revision)
    return {"revision": revision, "digest": digest if changed else None,
            "reconciled": reconciled}
