"""Captain coordination on the direct path.

A Captain is an agent chat that launches and coordinates native worker sessions through its
runtime's session tools. It keeps no local state. This host holds only the shift configuration,
the charter and each item worktree's writer credential file; everything else is server state.
"""

from datetime import UTC, datetime
import hashlib
from importlib import resources
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import stat
from string import Template

from . import host_merge, publication
from .api_client import APIError, quote_segment as _q
from .api_client import ExecutionPaginationError, RepeatedExecutionCursor, iter_executions, repository_remotes
from .charter import ShiftError, WRITER_STALL_DEFAULT_SECONDS
from . import claude_code, claude_readiness, codex_threads
from .codex_rpc import endpoint as codex_endpoint
from .work_cli import CREDENTIAL, KICKOFF
from .external_delivery import PULL_URL
from .flag_actions import owner_cleanup_flag, required_flag_actions
from .file_lock import wait_file_lock
from .git import run_git
from .github import GitHubClient, GitHubError, github_repository
from .issue_scout_client import read_scout_status
from .json_utils import write_json
from .json_utils import write_json as _write_credential
from .prepared_checks import install_npm, refresh_prepared_checks
from .workspaces import WorkspaceError, WorkspaceManager, git
from .session_links import PATH_LAUNCHED, has_session_workspace, session_reference
from .transitions import item_branch

# Owner-set idle wake backoff (decisions.md); actionable signals return to the first step.
WAKE_STEPS_SECONDS = (300, 600, 1800, 3600)
TRIGGER_PR = re.compile(
    rf"(?:\[[^]\n]*\]\()?{PULL_URL.pattern}(?![\w-])|"
    r"(?<![\w/])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)\s*#([1-9][0-9]{0,9})\b"
    r"|#([1-9][0-9]{0,9})\b")
PERIODIC_AUDIT_SECONDS = 30 * 60
QUESTION_ESCALATION_SECONDS = 24 * 60 * 60
# The first wake follows registration; the second shows that the first one's turn finished and that the
# successor's own schedule works. The server's successorWakes matches this.
SUCCESSOR_WAKES = 2
# A handoff note that starts with this records an owner stop, so nobody succeeds the Captain.
STOP_NOTE = "Stop condition met:"
# The server's limit for a Captain's launch_blocker.
BLOCKER_LIMIT = 512
# A launch's staged intent. It becomes the live credential once the server accepts its nonce.
PENDING = "phalanx-writer.pending.json"
# Serializes staging, registration and promotion of that credential across local Captains.
LAUNCH_LOCK = "phalanx-writer.lock"
LAUNCH_LOCK_SECONDS = 120
# Per-Captain capacity-eligible executions at its last wake, in the worktree root; stale entries expire.
LAUNCH_OBSERVATION = ".phalanx-launch-observation.json"
LAUNCH_OBSERVATION_SECONDS = 7 * 24 * 60 * 60
READ_ONLY_WORKSPACE = ("This Captain has a read-only workspace. Dispatch requires a separately authorized "
                       "writable Captain using its own registration and native session tools.")


def shift_bounds(captain, charter, now=None):
    age = (now or datetime.now(UTC)) - datetime.fromisoformat(captain["created_at"])
    bounds = charter["shift"]
    due = []
    if age.total_seconds() >= bounds["max_hours"] * 3600:
        due.append(f"shift age reached {bounds['max_hours']} h")
    compactions = captain.get("compaction_count")
    return {"age_minutes": int(age.total_seconds() // 60), "wakes": captain["wake_count"], **bounds,
            "compaction_count": compactions, "handoff_due": due}


def runtime_readiness(config):
    if not config or config.get("workspace_read_only"):
        return {}
    readiness = {}
    if config.get("runtime") == claude_code.RUNTIME:
        readiness = claude_readiness.readiness(config)
    elif config.get("runtime") == "codex":
        readiness = codex_threads.readiness(**codex_endpoint(config))
    denied = write_access_blocker(config["worktrees"])
    if denied is None:
        return readiness
    # Missing access often breaks the runtime check too, so report both and never just one.
    blockers = [denied, *([readiness["blocker"]] if readiness.get("blocker") else [])]
    return {**readiness, "muster_folder": "not_writable", "blockers": blockers,
            "blocker": " ".join(blockers)[:BLOCKER_LIMIT]}


def write_access_blocker(worktrees):
    """Say why this session can't write to the muster folder's worktrees directory, or None if it can.

    Only a real write shows what a sandbox allows, on every OS: permission bits and `os.access` don't.
    """
    folder = Path(worktrees).absolute()
    try:
        while not folder.exists() and folder != folder.parent:
            folder = folder.parent
        probe = folder / f".phalanx-write-check-{secrets.token_hex(8)}"
        with probe.open("xb"):
            pass
        probe.unlink()
    except OSError as error:
        return (f"Missing write access: this session cannot write to the muster folder {str(folder)[:120]} "
                f"({error.strerror or type(error).__name__}). The owner must give it that access.")
    return None


def pickup_scope(api, charter, config=None, *, remotes=None, readiness=None):
    repositories = {}
    if config is not None:
        registered = repository_remotes(api) if remotes is None else remotes
        for repository, mapping in config["repositories"].items():
            if repository not in registered:
                continue
            reason = _mapping_block(config, repository, mapping)
            if reason is None:
                manager = WorkspaceManager(Path(mapping["checkout"]), registered[repository],
                                           Path(config["worktrees"]))
                base = mapping["base_branch"]
                try:
                    manager.resolve_origin_base(base)
                except WorkspaceError as error:
                    reason = f"Checkout blocked: {repository} on origin/{base}: {error}"
            if reason is None and readiness:
                reason = readiness.get("repository_blocks", {}).get(repository)
            repositories[repository] = reason
    scope = {"repositories": repositories, "charter_repositories": charter["repositories"]}
    # Provider scope for owner-set scoped dispatch pauses; account is optional operator config.
    if config is not None:
        if config.get("workspace_read_only"):
            scope["workspace_read_only"] = True
        for key in ("runtime", "account"):
            if config.get(key):
                scope[key] = config[key]
        if readiness and readiness["blocker"]:
            scope["launch_blocker"] = readiness["blocker"]
    return scope


def _mapping_block(config, repository, mapping):
    if not mapping:
        return f"Repository {repository} has no checkout mapping on this runner; use `python -m phalanx onboard`"
    if not mapping.get("checkout") or not mapping.get("base_branch"):
        return f"Repository {repository} mapping needs checkout and base_branch; use `python -m phalanx onboard`"
    if not Path(mapping["checkout"]).is_dir():
        return f"Repository {repository} checkout {mapping['checkout']} is missing; use `python -m phalanx onboard`"
    if (not config.get("workspace_read_only") and config.get("runtime") not in PATH_LAUNCHED
            and not has_session_workspace(config)):
        return "Native session_workspace is not configured on this runner"
    return None


def start(api, charter, session_ref, parent_id=None, *, runtime=None, config=None):
    session_ref = session_reference(session_ref, runtime)
    readiness = runtime_readiness(config)
    body = {"session_ref": session_ref, "charter_revision": charter["revision"],
            "pickup": pickup_scope(api, charter, config, readiness=readiness)}
    if parent_id:
        body["parent_id"] = parent_id
    # A lost reply replays the same registration instead of leaving a stale twin.
    key = "captain-" + hashlib.sha256(f"{session_ref}\0{parent_id or ''}".encode()).hexdigest()
    captain = api("/v1/captains", body=body, key=key)
    return {"captain": captain, "charter": charter, "shift": shift_bounds(captain, charter),
            **({"runtime_readiness": readiness} if readiness else {})}


def heartbeat(api, charter, captain_id, *, wake=False, state=None, focus=None, sessions=None,
              handoff_note=None, compaction_count=None, config=None, repository_blocks=(), repository_ready=(),
              current=None, next_wake_seconds=None, include_launch=True, remotes=None, readiness=None):
    """Post a heartbeat with the charter's current revision. Omitted fields keep their last value.

    That includes the declared `next_wake_seconds`, which extends the server's staleness window;
    the server keeps the Captain live through that wake even when writers are open.
    """
    if current is None:
        current = api(f"/v1/captains/{_q(captain_id)}")
    if sessions is None:
        sessions = [{key: value for key, value in session.items() if key != "first_seen"}
                    for session in current["sessions"]]
    body = {
        "charter_revision": charter["revision"],
        "wake_count": current["wake_count"] + int(wake),
        "state": state or current["state"],
        "focus": current["focus"] if focus is None else focus,
        "sessions": sessions,
        "handoff_note": current["handoff_note"] if handoff_note is None else handoff_note,
    }
    if config is not None and remotes is None:
        remotes = repository_remotes(api)
    if config is not None or current["charter_revision"] != charter["revision"]:
        scope_config = config
        if config is not None and current["pickup"].get("workspace_read_only"):
            scope_config = {**config, "workspace_read_only": True}
        if readiness is None:
            readiness = runtime_readiness(scope_config)
        scope = pickup_scope(api, charter, scope_config, remotes=remotes, readiness=readiness)
        if config is None and current["pickup"].get("launch_blocker"):
            scope["launch_blocker"] = current["pickup"]["launch_blocker"]
        repositories = dict(scope["repositories"])
        # Native trust observations persist until the runtime explicitly confirms readiness.
        repositories.update({repository: reason for repository, reason in current["pickup"]["repositories"].items()
                             if reason and reason.startswith("Runtime blocked:")})
        for repository in repository_ready:
            if repository not in repositories:
                raise ShiftError(f"Repository {repository} has no reported runner readiness")
            if repository in scope["repositories"]:
                repositories[repository] = scope["repositories"][repository]
            else:
                del repositories[repository]
        for repository, reason in repository_blocks:
            if repository not in repositories:
                raise ShiftError(f"Repository {repository} has no reported runner readiness")
            repositories[repository] = f"Runtime blocked: {reason}"
        body["pickup"] = {**scope, "repositories": repositories}
        if config is not None:
            machine = socket.gethostname().partition(".")[0].strip()
            if machine:
                body["pickup"]["machine_name"] = machine[:63]
    elif repository_ready or repository_blocks:
        raise ShiftError("Runner configuration is required to report repository readiness")
    if compaction_count is not None:
        body["compaction_count"] = compaction_count
    if next_wake_seconds is None:
        next_wake_seconds = current.get("next_wake_seconds")
    if next_wake_seconds is not None:
        body["next_wake_seconds"] = next_wake_seconds
    captain = api(f"/v1/captains/{_q(captain_id)}", body=body, method="PUT")
    result = {"captain": captain, "charter": charter, "shift": shift_bounds(captain, charter)}
    if readiness:
        result["runtime_readiness"] = readiness
    if include_launch:
        observed = status(api, charter, captain_id, captain=captain)
        result.update(_launch_obligation(observed, captain_id))
        if (config is not None and not captain["pickup"].get("workspace_read_only")
                and focus is not None and not result["launch_deficit"]):
            flags = refresh_prepared_checks(api, config, captain, observed["flags"], remotes)
            if flags is not observed["flags"]:
                result["flags"] = flags
    return result


def _summary(item):
    writer = item["writer"]
    ready_since = item.get("ready_since")
    eligible_since = ready_since
    if writer and writer["state"] == "ended":
        # A withdrawn or ended reservation makes the item launchable again only from its end.
        if ready_since and writer.get("ended_at"):
            eligible_since = max(ready_since, writer["ended_at"], key=datetime.fromisoformat)
        writer = None
    return {
        "item_id": item["item_id"], "execution_id": item["id"], "version": item["version"],
        "repository_id": item["repository_id"], "title": item["title"], "stage": item["stage"],
        "status": item["status"], "priority": item["priority"], "wait_reason": item["wait_reason"],
        "resume_trigger": item["resume_trigger"], "wait_age_seconds": item["wait_age_seconds"],
        "pickup": item["pickup"], "eligible_since": eligible_since, "retry_at_ms": item.get("retry_at_ms"),
        "last_advanced_at": item.get("last_advanced_at"),
        "blocked_prerequisites": item["blocked_prerequisite_count"], "blocked_by": item["blocked_by"],
        "primary_pr_url": item["primary_pr_url"],
        "writer": writer and {key: writer.get(key) for key in ("id", "state", "captain_id", "session_id",
                                                               "nonce", "created_at", "confirmed_at", "abandoned_at",
                                                               "last_progress_at", "progress_note",
                                                               "building_blocked")},
        # Present only on an owner handoff: the server-verified record of who takes this item over.
        **({"handoff": item["handoff"]} if item.get("handoff") else {}),
    }


def _open_executions(api):
    items, warnings = {}, []
    try:
        for item in iter_executions(api, "open"):
            execution_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(execution_id, str) or not execution_id or not isinstance(item.get("version"), int):
                raise ShiftError("Open-work observation has an invalid execution identity; retry full reconciliation")
            previous = items.get(execution_id)
            if previous is None:
                items[execution_id] = item
                continue
            if previous == item:
                continue
            warnings.append(f"Execution {execution_id} appeared with conflicting observations")
            items[execution_id] = max((previous, item), key=lambda row: row["version"])
    except RepeatedExecutionCursor as error:
        warnings.append(f"Open-work {error}")
    except ExecutionPaginationError as error:
        raise ShiftError(f"Open-work {error}") from error
    return list(items.values()), warnings


def required_dependency_actions(items):
    return [
        {"item_id": item["item_id"], "execution_id": item["id"], "version": item["version"],
         "prerequisite_id": edge["upstream_id"], "milestone": edge["milestone"], "reason": edge["reason"],
         "repair_options": ["Rerun the prerequisite for the required milestone",
                            "Remove or replace the edge with phx edit",
                            "Cancel the dependent with a disposition for its own dependents"]}
        for item in items for edge in item.get("stranded_dependencies", ())
    ]


def status(api, charter, captain_id=None, captain=None, *, issue_scout=None):
    """Flags, Captains and registered open items: what a wake reconciles."""
    capacity = api("/v1/dispatch/settings")
    items, observation_warnings = _open_executions(api)
    summaries = sorted(map(_summary, items), key=lambda item: item["execution_id"])
    created_at = {item["id"]: item["created_at"] for item in items}
    result = {
        "issue_scout": read_scout_status(api) if issue_scout is None else issue_scout,
        "flags": api("/v1/flags")["flags"],
        "captains": api("/v1/captains?limit=100&view=summary")["captains"],
        "items": summaries,
        "pickup_candidates": [item["item_id"] for item in sorted(
                                  summaries, key=lambda item: (("urgent", "normal", "low").index(item["priority"]),
                                                               created_at[item["execution_id"]],
                                                               item["execution_id"]))
                              if item["pickup"] and item["pickup"]["eligible"]
                              and (not captain_id or captain_id in item["pickup"]["captain_ids"])],
        "owner_handoffs": [item["item_id"] for item in summaries
                           if captain_id and item.get("handoff", {}).get("destination_captain_id") == captain_id],
        "active_writers": capacity["active_writers"],
        "max_writers": capacity["max_writers"],
        "building_writers": capacity["building_writers"],
        "max_building_writers": capacity["max_building_writers"],
        "building_reservations": capacity.get("building_reservations", []),
        "delivering_writers": capacity["delivering_writers"],
        "dispatch_paused": capacity["paused"],
        "dispatch_paused_scopes": capacity["paused_scopes"],
        "quota_pause_percent": capacity["quota_pause_percent"],
        "dispatch_quotas": capacity["quotas"],
        "observation_warnings": observation_warnings,
        **({"captain": captain if captain is not None else api(f"/v1/captains/{_q(captain_id)}")}
           if captain_id else {}),
    }
    result.update(_launch_obligation(result, captain_id))
    result["required_flag_actions"] = required_flag_actions(result["flags"], items, captain_id or "<id>")
    result["owner_cleanup_sessions"] = sorted({flag["session_id"] for flag in result["flags"]
                                                if owner_cleanup_flag(flag)})
    result["required_dependency_actions"] = required_dependency_actions(items)
    return result


def _launch_obligation(observed, captain_id):
    reserved = sum(row["slots"] for row in observed["building_reservations"])
    deficit = max(0, min(observed["max_building_writers"] - observed["building_writers"] - reserved,
                         observed["max_writers"] - observed["active_writers"],
                         len(observed["pickup_candidates"])))
    return {
        "launch_deficit": deficit,
        "required_fill_action": (
            f"Run phx shift launch --captain {captain_id or '<id>'} --fill; create/confirm each returned "
            "native session, then re-read capacity. Preserve current charter review requirements and "
            "reconcile uncertain launches by full nonce before retrying those items."
            if deficit else None),
    }


def _progress_actions(observed, captain_id, remotes, now, stall_seconds):
    repositories = {key: github_repository(remote or "") for key, remote in remotes.items()}
    registered = set(repositories.values()) - {None}
    token = os.environ.get("PHALANX_GITHUB_TOKEN", "").strip()
    states, errors = {}, {}
    result = {"resume_trigger_met": [], "writer_stalled": [], "resume_trigger_observation_errors": errors}

    for item in observed["items"]:
        writer = item["writer"]
        if not writer or writer["captain_id"] != captain_id or not writer["session_id"]:
            continue
        identity = {"item_id": item["item_id"], "execution_id": item["execution_id"],
                    "writer_id": writer["id"], "session_id": writer["session_id"]}
        if item["status"] == "waiting_for_external":
            trigger = item["resume_trigger"]
            repository = repositories.get(item["repository_id"])
            urls = {}
            for match in TRIGGER_PR.finditer(trigger or ""):
                reference = match[3]
                if match[1]:
                    repository = match[1].lower()
                elif reference and ("/" in reference or reference in repositories):
                    repository = repositories.get(reference, reference.lower())
                if repository not in registered:
                    errors[match[0]] = "PR reference could not be resolved to a registered GitHub repository"
                    break
                number = int(match[2] or match[4] or match[5])
                urls[f"https://github.com/{repository}/pull/{number}"] = (repository, number)
            else:
                for url, (repository, number) in urls.items():
                    if url in states or url in errors:
                        continue
                    if not token:
                        errors[url] = "PHALANX_GITHUB_TOKEN is not configured"
                        continue
                    owner, name = repository.split("/")
                    try:
                        pull = GitHubClient(owner, name, token=token).get_pull_request(number)
                    except (GitHubError, ValueError) as error:
                        errors[url] = str(error)
                    else:
                        states[url] = "merged" if pull.merged else pull.state
                if urls and all(states.get(url) in ("merged", "closed") for url in urls):
                    result["resume_trigger_met"].append(
                        {**identity, "resume_trigger": trigger, "pull_requests": {url: states[url] for url in urls}})
        elif not item["blocked_prerequisites"] and not writer["building_blocked"] and (
            item["status"] == "running" or (
                item["status"] == "queued" and item["eligible_since"] and not observed["dispatch_paused"]
            )
        ):
            retry_at = item["retry_at_ms"]
            since = max(map(datetime.fromisoformat, filter(None, (
                writer["confirmed_at"] or writer["created_at"],
                item["eligible_since"], item["last_advanced_at"], writer["last_progress_at"]))))
            if retry_at is not None:
                since = max(since, datetime.fromtimestamp(retry_at / 1000, UTC))
            age = (now - since).total_seconds()
            if age > stall_seconds:
                result["writer_stalled"].append(
                    {**identity, "last_progress_at": writer["last_progress_at"],
                     "stalled_since": since.isoformat(), "stall_age_seconds": int(age)})
    return result


def capacity_eligible(observed):
    """Executions eligible for free capacity now: pickup order, capped at the launch deficit.

    Items beyond the cap wait on capacity, which needs no hold.
    """
    by_id = {item["item_id"]: item for item in observed["items"]}
    return [by_id[item_id]["execution_id"] for item_id in observed["pickup_candidates"][:observed["launch_deficit"]]]


def observe_launch_eligibility(worktrees, captain_id, previous_wake_at, wake_at, eligible, now):
    """Record this wake's capacity-eligible executions; return those recorded at the previous wake.

    Only an observation from exactly the previous wake counts, so a missed, failed or interrupted
    observation restarts the two-wake count instead of reporting an early stall.
    """
    path = Path(worktrees) / LAUNCH_OBSERVATION
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with wait_file_lock(path.with_suffix(".lock"), timeout=5):
            recorded = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(recorded, dict):
                recorded = {}
            entry = recorded.get(captain_id)
            prior = set()
            if (previous_wake_at and isinstance(entry, dict) and entry.get("wake_at") == previous_wake_at
                    and isinstance(entry.get("eligible"), list)):
                prior = {value for value in entry["eligible"] if isinstance(value, str)}
            kept = {}
            for key, value in recorded.items():
                try:
                    if (now - datetime.fromisoformat(value["wake_at"])).total_seconds() < LAUNCH_OBSERVATION_SECONDS:
                        kept[key] = value
                except (TypeError, KeyError, ValueError):
                    continue
            if wake_at:
                kept[captain_id] = {"wake_at": wake_at, "eligible": sorted(eligible)}
            else:
                kept.pop(captain_id, None)
            write_json(path, kept)
            return prior
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).warning("Launch eligibility observation unavailable: %s", error)
        return set()


def launch_stalls(observed, captain_id, previous_wake_at, now, previously_eligible=frozenset()):
    """Items eligible for free capacity at this and the previous wake, still unlaunched.

    Eligibility already excludes holds, owner waits, dependencies, pauses and other scopes; a pause,
    hold, dependency, full capacity or other exclusion at either wake restarts the count. Each entry
    needs a launch now or a specific recorded blocker.
    """
    if not observed["launch_deficit"] or not previous_wake_at:
        return []
    previous = datetime.fromisoformat(previous_wake_at)
    by_execution = {item["execution_id"]: item for item in observed["items"]}
    stalls = []
    for execution_id in capacity_eligible(observed):
        item = by_execution[execution_id]
        since = item.get("eligible_since")
        # Readiness or a reservation ending after the previous wake also proves an interruption.
        if execution_id not in previously_eligible or not since or datetime.fromisoformat(since) > previous:
            continue
        age = max(0, int((now - datetime.fromisoformat(since)).total_seconds()))
        stalls.append({
            "item_id": item["item_id"], "execution_id": item["execution_id"], "eligible_since": since,
            "age_seconds": age,
            "reason": (f"Launch stall: eligible for {age // 60} min since {since}, still unlaunched across "
                       f"consecutive wakes with {observed['launch_deficit']} free writer slot(s) and no "
                       "recorded hold or owner decision"),
            "required_action": (f"Run phx shift launch --captain {captain_id} --item {item['item_id']} and "
                                "create/confirm its session from this Captain chat now, or record the specific "
                                "blocker with phx shift action --action held (or escalate under Owner decisions)"),
        })
    return stalls


def credential_path(worktree):
    result = run_git(worktree, "rev-parse", "--git-path", CREDENTIAL, check=False, error=ShiftError)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ShiftError(f"Cannot locate the writer credential in {worktree}: {detail}")
    return Path(worktree) / result.stdout.decode("utf-8", errors="surrogateescape").strip()


def _read_credential(path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ShiftError(f"Malformed writer credential: {path.name}") from None
    if not isinstance(data, dict) or not all(
        isinstance(value, str) and value and value.isascii() for value in (data.get("nonce"), data.get("token"))
    ):
        raise ShiftError(f"Malformed writer credential: {path.name}")
    return data


def _prepare_npm(worktree: Path, mapping: dict) -> None:
    lockfile = worktree / "package-lock.json"
    context = f"Cannot prepare workspace at {worktree}"
    try:
        lockfile_stat = lockfile.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ShiftError(f"{context}: cannot inspect package-lock.json: {exc}") from exc
    default_mode = "prepared_environment" if mapping.get("checks_environment") else "local"
    mode = mapping.get("npm_dependencies", default_mode)
    if mode == "prepared_environment" and mapping.get("checks_environment"):
        return

    if mode != "local":
        raise ShiftError(f"{context}: npm_dependencies must be local or prepared_environment "
                         "with a configured checks_environment")
    if (not stat.S_ISREG(lockfile_stat.st_mode)
            or not git(worktree, "ls-files", "--", "package-lock.json").strip()):
        raise ShiftError(f"{context}: package-lock.json must be a tracked regular file")
    modules = worktree / "node_modules"
    if modules.is_symlink() or modules.is_junction():
        raise ShiftError(f"{context}: node_modules is linked; configure the prepared checks environment")
    try:
        install_npm(worktree)
    except ShiftError as exc:
        raise ShiftError(f"{context}: {exc}") from exc


def shift_prompt_command(work_command):
    """The `shift prompt` command run by the same client prefix as `work_command`."""
    prefix, separator, last = work_command.rstrip().rpartition(" ")
    return f"{prefix} shift prompt" if separator and last == "work" else "phx shift prompt"


def kickoff(item, worktree, nonce, work_command, base, checks_environment=None, *, writer_authority=None):
    criteria = item.get("acceptance_criteria") or []
    mode = item["execution"]["state"]["publication_mode"]
    if mode == "draft":
        publication = (
            f"open one draft PR with an explicit base (`gh pr create --draft --base {base}`). "
            "Reuse the branch's open PR instead of creating another. Disable any existing auto-merge "
            "(`gh pr merge --disable-auto`); if it is ready, convert it to draft (`gh pr ready --undo`). "
            f"Retarget it to `{base}` if needed. Never promote, enable auto-merge or merge this PR, "
            "even for a `checked_in` target. Delivery stops at a verified draft."
        )
    else:
        publication = (
            f"open one ready (not draft) PR with an explicit base (`gh pr create --base {base}`). "
            "Reuse the branch's open PR instead of creating another: mark it ready if it is a draft "
            f"(`gh pr ready`) and retarget it to `{base}` if needed. "
            "Publication does not require enabling auto-merge: submit the PR URL and retain "
            "this writer in delivery while gates remain outstanding. Before merging or enabling "
            "auto-merge, satisfy the Merge decision section above."
        )
    template = Template(_read_prompt("worker"))
    report_probe = (resources.files("phalanx").joinpath("prompts", "report-probe.md").read_text(encoding="utf-8")
                    if item["execution"]["state"]["target"] == "report" else "")
    issue = item.get("source_issue")
    source_issue = Template(_read_prompt("issue-delivery")).substitute(
        repository=issue["repository"], number=issue["number"], work=work_command) + "\n" if issue else ""
    return template.substitute(
        item_id=item["id"], execution_id=item["execution"]["id"], repository=item["repository_id"],
        target=item["execution"]["state"]["target"], goal=item["goal"], worktree=worktree, nonce=nonce, work=work_command,
        shift_prompt=shift_prompt_command(work_command), base=base, branch=item_branch(item["id"]), publication=publication, publication_mode=mode,
        report_probe=report_probe,
        source_issue=source_issue,
        checks_environment=(f"`{checks_environment}`" if checks_environment is not None
                            else "Not configured. Do not guess an interpreter or command prefix."),
        criteria="\n".join(f"- {entry}" for entry in criteria) or "- None beyond the goal",
        writer_authority=json.dumps(writer_authority, ensure_ascii=True, indent=2),
        context="\n".join("    " + line for line in
                          json.dumps(item.get("context_links") or [], ensure_ascii=True, indent=2).splitlines()),
    )


def _read_only_receipt(api, config, captain_id, item_id, replaces):
    observed = api(f"/v1/operator/items/{_q(item_id)}")["item"]
    execution_id, writer = observed["id"], observed["writer"]
    if not writer or writer["captain_id"] != captain_id or not writer["nonce"]:
        raise ShiftError(READ_ONLY_WORKSPACE)
    repository = observed["repository_id"]
    remote = repository_remotes(api).get(repository)
    mapping = config["repositories"].get(repository)
    if remote is None or not mapping or not mapping.get("checkout"):
        raise ShiftError(f"{READ_ONLY_WORKSPACE} Cannot locate the existing intent without its verified checkout.")
    manager = WorkspaceManager(Path(mapping["checkout"]), remote, Path(config["worktrees"]))
    common = manager.verify_checkout()
    worktree, branch, _ = manager.reserved_location(common, item_id)
    git_dir, _ = manager.worktree_identity(worktree, branch, common)
    intent = {"item_id": item_id, "execution_id": execution_id, "captain_id": captain_id,
              "replaces": replaces, "nonce": writer["nonce"]}
    if not any(all(saved.get(key) == value for key, value in intent.items())
               for saved in map(_read_credential, (git_dir / PENDING, git_dir / CREDENTIAL))):
        raise ShiftError(f"{READ_ONLY_WORKSPACE} No local intent matches the full writer nonce.")
    return {"outcome": "receipt_only", "item_id": item_id, "execution_id": execution_id,
            "writer": writer, "workspace_blocker": READ_ONLY_WORKSPACE}


def _launch_readiness(api, config, charter, captain):
    readiness = runtime_readiness(config)
    if readiness.get("blocker") != captain["pickup"].get("launch_blocker"):
        heartbeat(api, charter, captain["id"], config=config, current=captain, include_launch=False,
                  readiness=readiness)
    return readiness


def launch(api, config, charter, captain_id, item_id, *, replaces=None,
           independent_final_head_review=False, charter_revision=None, _on_registration=None, _readiness=None):
    """Prepare the item's worktree and register a writer intent, ready for its session to launch.

    The nonce and token are staged in a pending file next to the worktree's credential before
    registering, so a rerun after a lost reply replays the same registration. The pending file
    replaces the live credential only once the server accepts that nonce, so a refused launch never
    disturbs the current writer. Only an ended writer gets a new nonce.
    """
    if charter_revision is not None and charter_revision != charter["revision"]:
        raise ShiftError("Charter revision changed; re-read current requirements before launch")
    if independent_final_head_review and charter_revision is None:
        raise ShiftError("Independent final-head review projection requires --charter-revision")
    captain = api(f"/v1/captains/{_q(captain_id)}") if not config.get("workspace_read_only") else None
    if captain is None or captain["pickup"].get("workspace_read_only"):
        return _read_only_receipt(api, config, captain_id, item_id, replaces)
    readiness = _launch_readiness(api, config, charter, captain) if _readiness is None else _readiness
    if readiness.get("blocker"):
        raise ShiftError(readiness["blocker"])
    item = api(f"/v1/items/{_q(item_id)}")
    repository = item["repository_id"]
    remote = repository_remotes(api).get(repository)
    if remote is None:
        raise ShiftError(f"Repository {repository} is not registered; the owner must register it first")
    mapping = config["repositories"].get(repository)
    reason = _mapping_block(config, repository, mapping)
    if reason is not None:
        raise ShiftError(reason)
    session_name = item.get("writer_session_name")
    if not isinstance(session_name, str) or not session_name:
        raise ShiftError("The item response has no writer session name; update the Phalanx server before launching writers")
    writer_authority = {
        "charter_revision": charter["revision"],
        "repository": repository,
        "independent_final_head_review": "required" if independent_final_head_review else "unspecified",
    }
    execution = item["execution"]
    execution_status = execution["state"]["status"]
    if replaces is None and execution_status in {"queued", "waiting_for_input"}:
        observed = api(f"/v1/operator/items/{_q(item_id)}")["item"]
        writer = observed["writer"]
        if execution_status == "waiting_for_input" and not (writer and writer["state"] != "ended"):
            raise ShiftError("Execution is waiting for input; reconcile the wait before reserving a writer")
        decision = observed["pickup"]
        if decision and not decision["eligible"]:
            raise ShiftError(decision["reason"])
        if decision and captain_id not in decision["captain_ids"]:
            raise ShiftError("This runner is not eligible for pickup; use a Captain with a verified checkout, "
                             "native trust and an unpaused dispatch scope")
    manager = WorkspaceManager(Path(mapping["checkout"]), remote, Path(config["worktrees"]))
    base = item.get("target_branch") or mapping["base_branch"]
    workspace = manager.prepare_from_origin(item_id, branch=base)
    path = credential_path(workspace.path)
    pending = path.with_name(PENDING)
    intent = {"item_id": item_id, "execution_id": item["execution"]["id"], "captain_id": captain_id,
              "replaces": replaces}

    def matches(data):
        return data.get("nonce") and all(data.get(key) == value for key, value in intent.items())

    route = f"/v1/items/{_q(item_id)}/executions/{_q(intent['execution_id'])}/writer"
    version = item["execution"]["version"]
    work_command = config.get("work_command", "python -m phalanx work")
    # Concurrent Captains on one host share this worktree: without the lock, a losing launch can
    # overwrite the winner's staged credential before it is promoted.
    with wait_file_lock(path.with_name(LAUNCH_LOCK), error=ShiftError, timeout=LAUNCH_LOCK_SECONDS):
        # npm ci replaces node_modules, so never run it over a current or replayable writer.
        if not path.exists() and not pending.exists():
            _prepare_npm(workspace.path, mapping)
        saved = next((data for data in map(_read_credential, (pending, path)) if matches(data)), None)
        access = None
        if saved is None and execution["state"]["target"] != "report" and github_repository(remote):
            # Refuse before reserving: a writer that cannot publish would fail only after development.
            objects = run_git(workspace.path, "rev-parse", "--path-format=absolute", "--git-path", "objects",
                              error=ShiftError).stdout.decode("utf-8", errors="surrogateescape").strip()
            access = publication.check_access(remote, objects, workspace.head)
        # Another intent's staged credential, kept for its lost-reply replay if this launch is refused.
        prior = pending.read_bytes() if saved is None and pending.exists() else None
        try:
            for fresh in (False, True):
                if fresh or saved is None:
                    saved = {**intent, "base_url": config["base_url"], "nonce": secrets.token_urlsafe(16),
                             "token": secrets.token_urlsafe(32)}
                    _write_credential(pending, saved)
                if fresh:
                    version = api(f"/v1/items/{_q(item_id)}")["execution"]["version"]
                body = {
                    "expected_version": version,
                    "captain_id": captain_id, "runtime": config["runtime"], "nonce": saved["nonce"],
                    "token_digest": hashlib.sha256(saved["token"].encode()).hexdigest(),
                    "replaces": replaces, "replaced_stopped": replaces is not None,
                }
                if independent_final_head_review and execution["state"]["target"] != "report":
                    body["independent_review_charter_revision"] = charter_revision
                if _on_registration is not None:
                    _on_registration()
                binding = api(route, body=body)
                if binding["writer"]["state"] != "ended":
                    break
            else:
                raise ShiftError("The new writer ended at registration; inspect the item")
        except ValueError as error:
            if prior is not None and getattr(error, "status", None) == 409:
                pending.write_bytes(prior)
            raise
        nonce = saved["nonce"]
        if _read_credential(pending).get("nonce") == nonce:
            os.replace(pending, path)
        text = kickoff(item, workspace.path, nonce, work_command, base, mapping.get("checks_environment"),
                       writer_authority=writer_authority)
        data = text.encode("utf-8")
        staged = path.with_name(KICKOFF)
        temporary = staged.with_name(KICKOFF + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, staged)
    digest = hashlib.sha256(data).hexdigest()
    return {
        "item_id": item_id, "execution_id": binding["id"], "version": binding["version"],
        "stage": binding["state"]["stage"], "status": binding["state"]["status"], "writer": binding["writer"],
        "worktree": str(workspace.path), "repository": {"id": repository, **mapping},
        "session_workspace": config.get("session_workspace"),
        "session_name": session_name,
        "session_identity": {"item_id": item_id, "writer_id": binding["writer"]["id"], "writer_nonce": nonce},
        "writer_authority": writer_authority,
        **({"publication_access": access} if access else {}),
        "kickoff_sha256": digest,
        "launch_prompt": launch_prompt(nonce, item_id, workspace.path, work_command, digest),
        "kickoff": text,
    }


def launch_prompt(nonce, item_id, worktree, work_command, digest):
    """The short native-session prompt that delivers the staged canonical kickoff unchanged."""
    return (f"Phalanx writer nonce {nonce} for item {item_id}. In the item worktree `{worktree}`, run "
            f"`{work_command} kickoff --sha256 {digest}` and follow its output exactly as your instructions. "
            "If it fails, do no work: report its exact error to the Captain.")


def _read_prompt(name):
    return resources.files("phalanx").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")


def prompt(name):
    text = _read_prompt(name)
    if name in {"captain", "keeper"}:
        text += "\n" + prompt("forwarding")
    elif name == "worker":
        text = text.replace("$report_probe", "")
    return text


def _since(timestamp, now):
    return (now - datetime.fromisoformat(timestamp)).total_seconds()


def next_wake(api, charter, captain, now=None, *, items=None, flags=None):
    """Recommend prompt wakes for changes and bounded audits for unchanged open work.

    An open writer alone is not actionable: new native confirmations and writer progress are.
    Open work and flags still receive a progress/stall audit at least every 30 minutes.
    """
    now = now or datetime.now(UTC)
    max_wake = captain.get("max_wake_seconds")
    if max_wake is None:
        max_wake = WAKE_STEPS_SECONDS[-1]
        logging.getLogger(__name__).warning("Captain response lacks a wake cap; using the last local backoff step")
    reinforcement = captain["reinforcement"]
    reinforcement_seconds = reinforcement.get("interval_seconds")
    if reinforcement_seconds is None:
        reinforcement_seconds = reinforcement["interval_minutes"] * 60
    first = WAKE_STEPS_SECONDS[0]
    created_at = datetime.fromisoformat(captain["created_at"])
    wake_at = (datetime.fromisoformat(captain["wake_at"]) if captain.get("wake_at")
               else min(created_at, datetime.fromisoformat(captain["heartbeat_at"])))
    elapsed = (now - wake_at).total_seconds()
    if items is None:
        items, warnings = _open_executions(api)
        for warning in warnings:
            logging.getLogger(__name__).warning("%s", warning)
    mappings = captain["pickup"]["repositories"]
    items = [item for item in items if item["repository_id"] in mappings
             or (item["writer"] and item["writer"].get("captain_id") == captain["id"])]
    signals = []
    if flags is None:
        flags = api("/v1/flags")["flags"]
    overdue = {flag["execution_id"]: flag for flag in flags if flag.get("kind") == "active_overdue"}
    investigations = [
        {"item_id": item["item_id"], "execution_id": item["id"],
         "status": item["status"], "wait_reason": item["wait_reason"],
         "resume_trigger": item["resume_trigger"], "evidence": overdue[item["id"]]["reason"],
         "recovery": overdue[item["id"]]["recovery"]}
        for item in items if item.get("stage") == "development" and item.get("id") in overdue
    ]
    dependency_actions = required_dependency_actions(items)
    if dependency_actions:
        signals.append("stranded prerequisites require repair")
    if captain["state"] != "active":
        signals.append(f"Captain is {captain['state']}")
    elif captain.get("handoff_note") or captain.get("successors"):
        signals.append("successor handoff pending")
    open_writers = [item["writer"] for item in items
                    if item["writer"] and item["writer"]["state"] != "ended"]
    if any(not writer.get("confirmed_at") and writer.get("created_at")
           and wake_at < datetime.fromisoformat(writer["created_at"]) <= now
           for writer in open_writers):
        signals.append("writer confirmation pending")
    elif any(writer.get("confirmed_at")
             and wake_at < datetime.fromisoformat(writer["confirmed_at"]) <= now
             for writer in open_writers):
        signals.append("writer confirmed")
    elif any(writer.get("last_progress_at")
             and wake_at < datetime.fromisoformat(writer["last_progress_at"]) <= now
             for writer in open_writers):
        signals.append("recent writer progress")
    if any(item["pickup"] and item["pickup"]["eligible"] and captain["id"] in item["pickup"]["captain_ids"]
           for item in items):
        signals.append("pickup candidates")
    if any(item["status"] == "waiting_for_input" and item["wait_age_seconds"] is not None
           and item["wait_age_seconds"] < elapsed for item in items):
        signals.append("new questions")
    if any(item["status"] == "waiting_for_input" and item["wait_age_seconds"] is not None
           and item["wait_age_seconds"] >= QUESTION_ESCALATION_SECONDS
           and item["wait_age_seconds"] - elapsed < QUESTION_ESCALATION_SECONDS
           for item in items):
        signals.append("question escalation due")
    if any(_since(flag["first_seen"], now) < elapsed for flag in flags):
        signals.append("new flags")
    if signals:
        step = first
    elif items or flags:
        step = PERIODIC_AUDIT_SECONDS
    else:
        previous = captain.get("next_wake_seconds") or first
        step = next((value for value in WAKE_STEPS_SECONDS if value > previous), max_wake)
    step = min(step, max_wake)
    age = (now - created_at).total_seconds()
    question_deadlines = [
        QUESTION_ESCALATION_SECONDS - item["wait_age_seconds"]
        for item in items if item["status"] == "waiting_for_input"
        and item["wait_age_seconds"] is not None
        and item["wait_age_seconds"] < QUESTION_ESCALATION_SECONDS
    ]
    timed = [reinforcement_seconds - age % reinforcement_seconds,
             charter["shift"]["max_hours"] * 3600 - age,
             *(due for due in question_deadlines if due > 0)]
    seconds = min([step, *(due for due in timed if due > 0)])
    seconds = max(60, int(seconds) // 60 * 60)
    # The declared step keeps the ladder's position across bounded wakes and only widens
    # liveness up to the step, never past the server cap.
    periodic_audit_due = bool(items or flags) and elapsed >= PERIODIC_AUDIT_SECONDS
    return {"seconds": seconds, "minutes": seconds // 60, "step_seconds": step, "idle": not signals,
            "actionable": bool(signals), "periodic_audit_due": periodic_audit_due,
            "overdue_development_investigations": investigations,
            "required_dependency_actions": dependency_actions,
            "audit_interval_seconds": PERIODIC_AUDIT_SECONDS,
            "reason": ", ".join(signals) or (
                "periodic progress/stall audit" if items or flags
                else "no work signal since the previous heartbeat")}


def launch_fill(api, config, charter, captain_id, *, independent_final_head_review=False,
                charter_revision=None):
    """Reserve a bounded batch through the same atomic, replayable per-item admission."""
    if config.get("workspace_read_only"):
        raise ShiftError(READ_ONLY_WORKSPACE)
    captain = api(f"/v1/captains/{_q(captain_id)}")
    if captain["pickup"].get("workspace_read_only"):
        raise ShiftError(READ_ONLY_WORKSPACE)
    readiness = _launch_readiness(api, config, charter, captain)
    if readiness.get("blocker"):
        raise ShiftError(readiness["blocker"])
    observed = status(api, charter, captain_id)
    launches, errors = [], []

    def mark_registration():
        nonlocal registration_started
        registration_started = True

    deficit = observed["launch_deficit"]
    for item_id in observed["pickup_candidates"]:
        if len(launches) >= deficit:
            break
        registration_started = False
        try:
            launches.append(launch(api, config, charter, captain_id, item_id,
                                   independent_final_head_review=independent_final_head_review,
                                   charter_revision=charter_revision, _on_registration=mark_registration,
                                   _readiness=readiness))
        except (APIError, ShiftError, WorkspaceError, OSError) as error:
            if registration_started:
                errors.append({"item_id": item_id, "reason": str(error),
                               "recovery": "Reservation may have been accepted. Reconcile this item, its "
                                           "credential and full-nonce native inventory before retrying it."})
                break
            errors.append({"item_id": item_id, "reason": f"Not reserved: {error}",
                           "recovery": "Resolve this item's preparation blocker before retrying it."})
    scout_status = observed["issue_scout"]
    return {"outcome": "partial" if errors else "succeeded",
            "launches": launches, "errors": errors, "reserved_count": len(launches),
            "initial_launch_deficit": deficit,
            **({"runtime_readiness": readiness} if readiness else {}),
            **({"issue_scout": scout_status} if "observation_error" in scout_status else {}),
            "next_action": "Create/confirm returned sessions by full nonce, then re-read status and fill remaining "
                           "capacity without retrying items whose errors are unresolved."}


def wake(api, charter, captain_id, *, config):
    from .issue_scout_client import scout

    workflow = prompt("captain")
    instructions = prompt("wake")
    current = api(f"/v1/captains/{_q(captain_id)}")
    predecessor = trial_predecessor(api, current)
    if predecessor is not None:
        return _trial_wake(api, charter, current, predecessor, config)
    items, _ = _open_executions(api)
    flags = api("/v1/flags")["flags"]
    upcoming = next_wake(api, charter, current, items=items, flags=flags)
    remotes = repository_remotes(api)
    result = heartbeat(api, charter, captain_id, wake=True, config=config, current=current,
                       next_wake_seconds=upcoming["step_seconds"], include_launch=False, remotes=remotes)
    captain = result["captain"]
    result["next_wake"] = upcoming
    if captain["state"] == "active" and captain["successors"]:
        result["successor"] = successor_status(api, captain)
    result["shift"] = shift_bounds(captain, charter, datetime.fromisoformat(captain["heartbeat_at"]))
    result["instructions"] = instructions
    result["reinforcement"] = {**captain["reinforcement"]}
    if result["reinforcement"]["due"]:
        result["reinforcement"]["workflow"] = workflow
        result["reinforcement"]["acknowledgement_arguments"] = [
            "shift", "ack-reinforcement", "--captain", captain_id,
            "--interval", str(result["reinforcement"]["interval"])]
    scout_status = scout(api, captain_id)
    result["issue_scout"] = scout_status
    latest_captain = api(f"/v1/captains/{_q(captain_id)}")
    # The Scout result already includes its recovery observation; omit only claim metadata.
    scout_view = {key: value for key, value in scout_status.items() if key not in ("claim", "blocked_reason")}
    observed = status(api, charter, captain_id, captain=latest_captain, issue_scout=scout_view)
    result["status"] = observed
    result.update({key: observed[key] for key in ("launch_deficit", "required_fill_action")})
    read_only = latest_captain["pickup"].get("workspace_read_only")
    if not read_only and not observed["launch_deficit"]:
        refreshed = refresh_prepared_checks(api, config, latest_captain, observed["flags"], remotes)
        if refreshed != observed["flags"]:
            observed["flags"] = refreshed
            items, _ = _open_executions(api)
            observed["required_flag_actions"] = required_flag_actions(refreshed, items, captain_id)
    result["required_flag_actions"] = observed["required_flag_actions"]
    result["owner_cleanup_sessions"] = observed["owner_cleanup_sessions"]
    result["required_dependency_actions"] = observed["required_dependency_actions"]
    now = datetime.fromisoformat(captain["heartbeat_at"])
    result.update(_progress_actions(observed, captain_id, remotes, now,
                                    config.get("writer_stall_seconds", WRITER_STALL_DEFAULT_SECONDS)))
    if read_only:
        result["workspace_blocker"] = READ_ONLY_WORKSPACE
        result["launch_stalls"] = []
        return result
    result["required_publication_actions"] = publication.required_actions(
        config, observed["items"], captain_id, remotes)
    try:
        result["required_merge_actions"] = host_merge.required_actions(api, config, captain_id)
    except APIError as error:
        # A server without this route must not stop the rest of the wake.
        result["required_merge_actions"], result["merge_requests_error"] = [], str(error)
    previously_eligible = observe_launch_eligibility(
        config["worktrees"], captain_id, current.get("wake_at"), captain.get("wake_at"),
        capacity_eligible(observed), now)
    result["launch_stalls"] = launch_stalls(observed, captain_id, current.get("wake_at"), now, previously_eligible)
    return result


def trial_predecessor(api, captain):
    """Return the predecessor that still coordinates, or None once this Captain may coordinate itself.

    Only a predecessor that began a handoff holds its successor on trial, as the server's onTrial says.
    """
    if captain["state"] != "active" or not captain.get("parent_id"):
        return None
    try:
        parent = api(f"/v1/captains/{_q(captain['parent_id'])}")
    except APIError as error:
        if error.status == 404:  # Its registration was removed after it ended.
            return None
        raise
    return parent if parent["state"] == "active" and parent["live"] and parent["handoff_note"] else None


def _trial_wake(api, charter, current, predecessor, config):
    """Record one wake and this session's readiness, and nothing that its predecessor still covers."""
    result = heartbeat(api, charter, current["id"], wake=True, config=config, current=current,
                       next_wake_seconds=WAKE_STEPS_SECONDS[0], include_launch=False)
    captain = result["captain"]
    return {**result, "launch_deficit": 0,
            "next_wake": {"seconds": WAKE_STEPS_SECONDS[0], "minutes": WAKE_STEPS_SECONDS[0] // 60,
                          "reason": "proving this successor can work"},
            "handoff_trial": {
                "predecessor_id": predecessor["id"], "wake_count": captain["wake_count"],
                "required_wakes": SUCCESSOR_WAKES, "blocker": captain["pickup"].get("launch_blocker"),
                "next": "End this turn now. Your predecessor is still on shift and covers all work: don't launch, "
                        "reconcile, message writers, clean up or answer anything. Keep your scheduled wakes; a later "
                        "wake returns the full status once you are the Captain on shift."}}


def successor_status(api, captain):
    """Say whether this Captain's successor has proved that it can work, so this Captain may leave.

    The server's `successor_blocked` flag applies the same rule and tells the owner once if it takes too long.
    """
    if not captain["successors"]:
        return {"status": "none", "next": "No successor has registered. Create one only if you haven't already; "
                                          "stay on shift and keep covering work."}
    rows = [row for row in (api(f"/v1/captains/{_q(successor)}") for successor in captain["successors"])
            if row["state"] != "ended"]
    if not rows:
        return {"status": "ended", "captain_ids": captain["successors"],
                "next": "The successor ended before taking over. Stay on shift and start no other: after 30 minutes the "
                        "owner is told, and decides when to start one that has the access it needs."}
    rows = [row for row in rows if row["live"]] or rows
    if len(rows) != 1:
        return {"status": "ambiguous", "captain_ids": captain["successors"],
                "next": "There isn't exactly one open successor. Stay on shift, reconcile them and start no other."}
    row, = rows
    blockers = [row["pickup"]["launch_blocker"]] if row["pickup"].get("launch_blocker") else []
    if row["pickup"].get("workspace_read_only") and not captain["pickup"].get("workspace_read_only"):
        blockers.append("Missing write access: its workspace is read-only.")
    ready = row["state"] == "active" and row["live"] and row["wake_count"] >= SUCCESSOR_WAKES and not blockers
    return {"status": "ready" if ready else "blocked" if blockers else "registered", "captain_id": row["id"],
            "state": row["state"], "live": row["live"], "wake_count": row["wake_count"], "blockers": blockers,
            "next": "The successor is registered and waking on its own. Finish ending this shift." if ready else
                    "The successor hasn't proved that it can work yet. Stay on shift, keep your own wakes and recheck "
                    "on your next one. Never start another: after 30 minutes the owner is told what is wrong."}


def handoff(api, charter, captain_id, note, command, *, config=None):
    """Save the handoff, say how to launch or find the successor, and start ending once it has proved itself.

    Until then this Captain stays active and covers the work, so a successor that can't work never
    leaves the host without a Captain. A recorded stop ends at once, because nobody takes over.

    The server names the successor after this Captain, so a rerun after a lost reply finds the chat
    it already launched instead of starting a second one. The kickoff names `command`, the concrete
    `phx shift` command, because a new chat can't know which command printed it.
    """
    current = api(f"/v1/captains/{_q(captain_id)}")
    successor = successor_status(api, current)
    leaving = current["state"] != "active" or successor["status"] == "ready" or note.startswith(STOP_NOTE)
    ending = heartbeat(api, charter, captain_id, state="ending" if leaving else "active", handoff_note=note,
                       config=config)
    captain = ending["captain"]
    successors = [api(f"/v1/captains/{_q(successor)}") for successor in captain["successors"]]
    return {
        **ending,
        "open_intents": captain["open_intents"],
        "successors": successors,
        "successor": successor,
        "session_name": captain["successor_name"],
        "session_name_identity": "Launch nonce derived from the predecessor, not the new Captain's ID",
        "off_shift_instructions": prompt("forwarding"),
        "kickoff": (f"You succeed predecessor Phalanx Captain {captain_id}; that is not your Captain ID. "
                    f"In this chat, `phx shift` means `{command}`. "
                    f"On your first wake, run "
                    f"`phx shift start --session-ref <your native session ID> --parent {captain_id}`. "
                    f"It stays on shift until you have recorded {SUCCESSOR_WAKES} wakes with no launch blocker.\n\n"
                    + prompt("captain")),
    }
