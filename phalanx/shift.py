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
import shutil
import stat
import subprocess
from string import Template
import unicodedata
from urllib.parse import urlencode

from .api_client import APIError, quote_segment as _q
from .charter import ShiftError
from .work_cli import CREDENTIAL
from .file_lock import wait_file_lock
from .git import run_git
from .json_utils import write_json as _write_credential
from .workspaces import WorkspaceError, WorkspaceManager, git
from .display_text import reason_text, short_title
from .session_links import session_reference
from .transitions import item_branch

# Owner-set idle wake backoff (decisions.md); actionable signals return to the first step.
WAKE_STEPS_SECONDS = (300, 600, 1800, 3600, 7200)
PERIODIC_AUDIT_SECONDS = 30 * 60
REINFORCEMENT_SECONDS = 90 * 60
QUESTION_ESCALATION_SECONDS = 24 * 60 * 60
CONTEXT_TARGET_TOKENS = (50_000, 80_000)
CONTEXT_CHECKPOINT_AT = 60_000
# A launch's staged intent. It becomes the live credential once the server accepts its nonce.
PENDING = "phalanx-writer.pending.json"
# Serializes staging, registration and promotion of that credential across local Captains.
LAUNCH_LOCK = "phalanx-writer.lock"
LAUNCH_LOCK_SECONDS = 120
# The canonical project link in the worker PR-description footer; `pr_footer_url` overrides it.
DEFAULT_PR_FOOTER_URL = "https://github.com/caltseng/phalanx"


def shift_bounds(captain, charter, now=None):
    age = (now or datetime.now(UTC)) - datetime.fromisoformat(captain["created_at"])
    bounds = charter["shift"]
    due = []
    if age.total_seconds() >= bounds["max_hours"] * 3600:
        due.append(f"shift age reached {bounds['max_hours']} h")
    compactions = captain.get("compaction_count")
    return {"age_minutes": int(age.total_seconds() // 60), "wakes": captain["wake_count"], **bounds,
            "compaction_count": compactions, "handoff_due": due}


def context_advice(api, charter, captain_id, session_ref, *, used_tokens, runtime_method, canary):
    """Advise at a safe boundary; do not change registration, work, or native context."""
    if used_tokens is not None and used_tokens < 0:
        raise ShiftError("--used-tokens must be non-negative")
    captain = api(f"/v1/captains/{_q(captain_id)}")
    if captain["session_ref"] != session_ref:
        raise ShiftError("--session-ref does not match the registered Captain session")

    if captain["state"] != "active" or not captain["live"] or captain["successors"]:
        advice = "defer", "Reconcile the existing registration before elective compaction"
    elif captain["charter_revision"] != charter["revision"]:
        advice = "defer", "Apply current charter authority through the normal wake before compaction"
    elif shift_bounds(captain, charter)["handoff_due"]:
        advice = "defer", "Follow normal age-based rotation instead of elective compaction"
    elif used_tokens is None:
        advice = "unavailable", "Get working-context size from the exact native session, not usage totals"
    elif runtime_method is None:
        advice = "unavailable", "Verify a supported same-session method; see Captain context checkpoints"
    elif not canary:
        advice = "observe", "Baseline only; do not change existing compaction behavior"
    elif used_tokens < CONTEXT_CHECKPOINT_AT:
        advice = "continue", "Below the elective checkpoint threshold"
    else:
        advice = "prepare_checkpoint", "Preserve state at a safe boundary before using the verified native method"
    recommendation, reason = advice
    return {
        "captain_id": captain["id"], "session_ref": session_ref, "charter_revision": charter["revision"],
        "mode": "canary" if canary else "observe", "used_tokens": used_tokens,
        "runtime_method": runtime_method, "normal_range_tokens": CONTEXT_TARGET_TOKENS,
        "exception_required": None if used_tokens is None else used_tokens > CONTEXT_TARGET_TOKENS[1],
        "recommendation": recommendation, "reason": reason,
    }


def _repositories(api):
    return {entry["id"]: entry["remote"] for entry in api("/v1/repositories")}


def pickup_scope(api, charter, config=None, *, legacy_waits=()):
    repositories = {}
    verified_targets = []
    if config is not None:
        registered = _repositories(api)
        recovery_targets = {}
        for item in legacy_waits:
            recovery_targets.setdefault(item["repository_id"], []).append(item)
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
                if reason is None:
                    verified = {}
                    for item in recovery_targets.get(repository, []):
                        target = item.get("target_branch") or base
                        if target not in verified:
                            try:
                                if target != base:
                                    manager.resolve_origin_base(target)
                                ref = f"refs/heads/{target}"
                                refs = git(manager.checkout, "ls-remote", "--exit-code", "--refs", "origin", ref)
                                if not any(line.partition("\t")[2] == ref for line in refs.splitlines()):
                                    raise WorkspaceError(f"{ref} is not available on origin")
                            except WorkspaceError as error:
                                verified[target] = False
                                logging.getLogger(__name__).warning(
                                    "Cannot recover legacy pickup for %s until origin/%s is available: %s",
                                    repository, target, error)
                            else:
                                verified[target] = True
                        if verified[target]:
                            verified_targets.append(item["id"])
            repositories[repository] = reason
    scope = {"repositories": repositories, "charter_repositories": charter["repositories"]}
    if verified_targets:
        scope["verified_recovery_executions"] = verified_targets
    # Provider scope for owner-set scoped dispatch pauses; account is optional operator config.
    if config is not None:
        for key in ("runtime", "account"):
            if config.get(key):
                scope[key] = config[key]
    return scope


def _mapping_block(config, repository, mapping):
    if not mapping:
        return f"Repository {repository} has no checkout mapping on this runner; use `python -m phalanx onboard`"
    if not mapping.get("checkout") or not mapping.get("base_branch"):
        return f"Repository {repository} mapping needs checkout and base_branch; use `python -m phalanx onboard`"
    if not Path(mapping["checkout"]).is_dir():
        return f"Repository {repository} checkout {mapping['checkout']} is missing; use `python -m phalanx onboard`"
    if not config.get("session_workspace"):
        return "Native session_workspace is not configured on this runner"
    return None


def start(api, charter, session_ref, parent_id=None, *, runtime=None, config=None):
    session_ref = session_reference(session_ref, runtime)
    body = {"session_ref": session_ref, "charter_revision": charter["revision"],
            "pickup": pickup_scope(api, charter, config)}
    if parent_id:
        body["parent_id"] = parent_id
    # A lost reply replays the same registration instead of leaving a stale twin.
    key = "captain-" + hashlib.sha256(f"{session_ref}\0{parent_id or ''}".encode()).hexdigest()
    captain = api("/v1/captains", body=body, key=key)
    return {"captain": captain, "charter": charter, "shift": shift_bounds(captain, charter)}


def heartbeat(api, charter, captain_id, *, wake=False, state=None, focus=None, sessions=None,
              handoff_note=None, compaction_count=None, config=None, repository_blocks=(), repository_ready=(),
              current=None, next_wake_seconds=None, include_launch=True, legacy_waits=()):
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
    if config is not None or current["charter_revision"] != charter["revision"]:
        scope = pickup_scope(api, charter, config, legacy_waits=legacy_waits)
        repositories = dict(scope["repositories"])
        # Native trust observations persist until the runtime explicitly confirms readiness.
        for repository, reason in current["pickup"]["repositories"].items():
            if reason and reason.startswith("Runtime blocked:"):
                repositories[repository] = reason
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
    if include_launch:
        result.update(_launch_obligation(status(api, charter, captain_id, captain=captain), captain_id))
    return result


def _summary(item):
    writer = item["writer"]
    if writer and writer["state"] == "ended":
        writer = None
    return {
        "item_id": item["item_id"], "execution_id": item["id"], "version": item["version"],
        "repository_id": item["repository_id"], "title": item["title"], "stage": item["stage"],
        "status": item["status"], "priority": item["priority"], "wait_reason": item["wait_reason"],
        "resume_trigger": item["resume_trigger"], "wait_age_seconds": item["wait_age_seconds"],
        "pickup": item["pickup"],
        "blocked_prerequisites": item["blocked_prerequisite_count"], "blocked_by": item["blocked_by"],
        "primary_pr_url": item["primary_pr_url"],
        "writer": writer and {key: writer[key] for key in ("id", "state", "captain_id", "session_id",
                                                             "nonce", "created_at", "confirmed_at", "abandoned_at",
                                                             "last_progress_at", "progress_note")},
    }


def _open_executions(api):
    items, warnings, cursor, cursors = {}, [], None, set()
    for _ in range(100):
        query = {"kind": "open", "limit": 100, **({"cursor": cursor} if cursor else {})}
        page = api("/v1/operator/executions?" + urlencode(query))
        if ("items" not in page or not isinstance(page["items"], list) or "next_cursor" not in page
                or not isinstance(page["next_cursor"], (str, type(None)))):
            raise ShiftError("Open-work observation is incomplete; retry full reconciliation")
        for item in page["items"]:
            execution_id = item.get("id")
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
        next_cursor = page["next_cursor"]
        if not next_cursor:
            return list(items.values()), warnings
        if next_cursor in cursors:
            warnings.append("Open-work pagination cursor repeated")
            return list(items.values()), warnings
        cursors.add(next_cursor)
        cursor = next_cursor
    raise ShiftError("Open-work observation exceeded the 100-page reconciliation bound")


def status(api, charter, captain_id=None, captain=None, *, open_work=None, flags=None, issue_scout=None):
    """Flags, Captains and registered open items: what a wake reconciles."""
    items, observation_warnings = _open_executions(api) if open_work is None else open_work
    summaries = sorted(map(_summary, items), key=lambda item: item["execution_id"])
    created_at = {item["id"]: item["created_at"] for item in items}
    capacity = api("/v1/dispatch/settings")
    result = {
        "issue_scout": api("/v1/issue-scout") if issue_scout is None else issue_scout,
        "flags": api("/v1/flags")["flags"] if flags is None else flags,
        "captains": api("/v1/captains?limit=100")["captains"],
        "items": summaries,
        "pickup_candidates": [item["item_id"] for item in sorted(
                                  summaries, key=lambda item: (("urgent", "normal", "low").index(item["priority"]),
                                                               created_at[item["execution_id"]],
                                                               item["execution_id"]))
                              if item["pickup"] and item["pickup"]["eligible"]
                              and (not captain_id or captain_id in item["pickup"]["captain_ids"])],
        "active_writers": capacity["active_writers"],
        "max_writers": capacity["max_writers"],
        "building_writers": capacity["building_writers"],
        "max_building_writers": capacity["max_building_writers"],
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
    return result


def _launch_obligation(observed, captain_id):
    deficit = max(0, min(observed["max_building_writers"] - observed["building_writers"],
                         observed["max_writers"] - observed["active_writers"],
                         len(observed["pickup_candidates"])))
    return {
        "launch_deficit": deficit,
        "required_fill_action": (
            f"Run phx shift launch --captain {captain_id or '<id>'} --fill; create/confirm each returned "
            "native session, then repeat until launch_deficit is zero before other coordination. "
            "Preserve current charter review requirements and recover uncertain launches by full nonce."
            if deficit else None),
    }


def credential_path(worktree):
    result = run_git(worktree, "rev-parse", "--git-path", CREDENTIAL, check=False, error=ShiftError)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ShiftError(f"Cannot locate the writer credential in {worktree}: {detail}")
    return Path(worktree) / result.stdout.decode("utf-8", errors="surrogateescape").strip()


def _read_credential(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _npm_command() -> list[str]:
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    node = shutil.which("node")
    if not npm or not node:
        raise ShiftError("Node.js and npm are required on the Captain's PATH")
    cli = Path(npm).resolve()
    if os.name == "nt":
        cli = cli.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():
        raise ShiftError(f"Cannot locate npm's JavaScript CLI at {cli}")
    # Older npm versions can attempt to run Git dependency scripts despite --ignore-scripts.
    # Start the CLI directly with Node's child-process permission denied, even on Windows.
    return [node, "--experimental-permission", "--allow-fs-read=*", "--allow-fs-write=*", str(cli)]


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
        command = _npm_command() + ["ci", "--ignore-scripts", "--include=dev", "--no-audit",
                                    "--no-fund", "--prefix=.", "--global=false",
                                    "--dry-run=false", "--package-lock-only=false"]
    except ShiftError as exc:
        raise ShiftError(f"{context}: {exc}") from exc
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("PHALANX_") and key.upper() != "NODE_OPTIONS"}
    try:
        result = subprocess.run(command, cwd=worktree, env=env, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise ShiftError(f"{context}: npm ci --ignore-scripts timed out after 300 seconds") from exc
    except OSError as exc:
        raise ShiftError(f"{context}: could not start npm ci --ignore-scripts: {exc}") from exc
    if result.returncode:
        # Do not expose npm output, which may include private registry or package details.
        code = re.search(rb"(?m)^npm (?:ERR!|error) code ([A-Z][A-Z0-9_]+)\r?$", result.stderr)
        if b"bad option: --experimental-permission" in result.stderr:
            detail = ", Node.js 20+ with permission support is required"
        else:
            detail = f", {code[1].decode('ascii')}" if code else ""
        raise ShiftError(f"{context}: npm ci --ignore-scripts failed (exit {result.returncode}{detail})")


def kickoff(item, worktree, nonce, work_command, base, checks_environment=None, *, writer_authority=None,
            pr_footer_url=DEFAULT_PR_FOOTER_URL):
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
    template = Template(resources.files("phalanx").joinpath("prompts", "worker.md").read_text(encoding="utf-8"))
    report_probe = (resources.files("phalanx").joinpath("prompts", "report-probe.md").read_text(encoding="utf-8")
                    if item["execution"]["state"]["target"] == "report" else "")
    return template.substitute(
        item_id=item["id"], execution_id=item["execution"]["id"], repository=item["repository_id"],
        target=item["execution"]["state"]["target"], goal=item["goal"], worktree=worktree, nonce=nonce, work=work_command,
        base=base, branch=item_branch(item["id"]), publication=publication, publication_mode=mode,
        pr_footer_url=pr_footer_url,
        report_probe=report_probe,
        checks_environment=(f"`{checks_environment}`" if checks_environment is not None
                            else "Not configured. Do not guess an interpreter or command prefix."),
        criteria="\n".join(f"- {entry}" for entry in criteria) or "- None beyond the goal",
        writer_authority=json.dumps(writer_authority, ensure_ascii=True, indent=2),
        context="\n".join("    " + line for line in
                          json.dumps(item.get("context_links") or [], ensure_ascii=True, indent=2).splitlines()),
    )


def writer_session_name(goal):
    """Task words first; the suffix identifies Phalanx sessions, never individual writers."""
    text = goal if isinstance(goal, str) else ""
    text = re.sub(r"\S+://\S+", "[redacted]", text)
    text = "".join(" " if unicodedata.category(char).startswith("C") else char for char in text)
    text = reason_text(text, max(len(text), 40))
    text = re.sub(r"(?i)^(?:(?:please|give|provide|newly|created|the|a|an)\s+)+", "", text)
    return short_title(text or "Phalanx task", limit=34) + " [phx]"


def launch(api, config, charter, captain_id, item_id, *, replaces=None,
           independent_final_head_review=False, charter_revision=None):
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
    item = api(f"/v1/items/{_q(item_id)}")
    repository = item["repository_id"]
    remote = _repositories(api).get(repository)
    if remote is None:
        raise ShiftError(f"Repository {repository} is not registered; the owner must register it first")
    mapping = config["repositories"].get(repository)
    reason = _mapping_block(config, repository, mapping)
    if reason is not None:
        raise ShiftError(reason)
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
    # Concurrent Captains on one host share this worktree: without the lock, a losing launch can
    # overwrite the winner's staged credential before it is promoted.
    with wait_file_lock(path.with_name(LAUNCH_LOCK), error=ShiftError, timeout=LAUNCH_LOCK_SECONDS):
        # npm ci replaces node_modules, so never run it over a current or replayable writer.
        if not path.exists() and not pending.exists():
            _prepare_npm(workspace.path, mapping)
        saved = next((data for data in map(_read_credential, (pending, path)) if matches(data)), None)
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
                binding = api(route, body={
                    "expected_version": version,
                    "captain_id": captain_id, "runtime": config["runtime"], "nonce": saved["nonce"],
                    "token_digest": hashlib.sha256(saved["token"].encode()).hexdigest(),
                    "replaces": replaces, "replaced_stopped": replaces is not None,
                })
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
    return {
        "item_id": item_id, "execution_id": binding["id"], "version": binding["version"],
        "stage": binding["state"]["stage"], "status": binding["state"]["status"], "writer": binding["writer"],
        "worktree": str(workspace.path), "repository": {"id": repository, **mapping},
        "session_workspace": config.get("session_workspace"),
        "session_name": writer_session_name(item.get("goal")),
        "session_identity": {"item_id": item_id, "writer_id": binding["writer"]["id"], "writer_nonce": nonce},
        "writer_authority": writer_authority,
        "kickoff": kickoff(item, workspace.path, nonce, config.get("work_command", "python -m phalanx work"),
                           base, mapping.get("checks_environment"), writer_authority=writer_authority,
                           pr_footer_url=config.get("pr_footer_url", DEFAULT_PR_FOOTER_URL)),
    }


def prompt(name):
    text = resources.files("phalanx").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")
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
    first = WAKE_STEPS_SECONDS[0]
    elapsed = _since(captain["heartbeat_at"], now)
    heartbeat_at = datetime.fromisoformat(captain["heartbeat_at"])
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
    if captain["state"] != "active":
        signals.append(f"Captain is {captain['state']}")
    open_writers = [item["writer"] for item in items
                    if item["writer"] and item["writer"]["state"] != "ended"]
    if any(not writer.get("confirmed_at") and writer.get("created_at")
           and heartbeat_at < datetime.fromisoformat(writer["created_at"]) <= now
           for writer in open_writers):
        signals.append("writer confirmation pending")
    elif any(writer.get("confirmed_at")
             and heartbeat_at < datetime.fromisoformat(writer["confirmed_at"]) <= now
             for writer in open_writers):
        signals.append("writer confirmed")
    elif any(writer.get("last_progress_at")
             and heartbeat_at < datetime.fromisoformat(writer["last_progress_at"]) <= now
             for writer in open_writers):
        signals.append("recent writer progress")
    if any(item["pickup"] and item["pickup"]["eligible"] and captain["id"] in item["pickup"]["captain_ids"]
           for item in items):
        signals.append("pickup candidates")
    if any(item["status"] == "waiting_for_input" and item["wait_age_seconds"] is not None
           and item["wait_age_seconds"] < elapsed for item in items):
        signals.append("new owner questions")
    if any(item["status"] == "waiting_for_input" and item["wait_age_seconds"] is not None
           and item["wait_age_seconds"] >= QUESTION_ESCALATION_SECONDS
           and item["wait_age_seconds"] - elapsed < QUESTION_ESCALATION_SECONDS
           for item in items):
        signals.append("owner question escalation due")
    if any(_since(flag["first_seen"], now) < elapsed for flag in flags):
        signals.append("new flags")
    if signals:
        step = first
    elif items or flags:
        step = PERIODIC_AUDIT_SECONDS
    else:
        previous = captain.get("next_wake_seconds") or first
        step = next((value for value in WAKE_STEPS_SECONDS if value > previous), WAKE_STEPS_SECONDS[-1])
    age = _since(captain["created_at"], now)
    question_deadlines = [
        QUESTION_ESCALATION_SECONDS - item["wait_age_seconds"]
        for item in items if item["status"] == "waiting_for_input"
        and item["wait_age_seconds"] is not None
        and item["wait_age_seconds"] < QUESTION_ESCALATION_SECONDS
    ]
    timed = [REINFORCEMENT_SECONDS - age % REINFORCEMENT_SECONDS,
             charter["shift"]["max_hours"] * 3600 - age,
             *(due for due in question_deadlines if due > 0)]
    seconds = min([step, *(due for due in timed if due > 0)])
    seconds = max(60, int(seconds) // 60 * 60)
    # The declared step keeps the ladder's position across bounded wakes and only widens
    # liveness up to the step, never past the two-hour cap.
    periodic_audit_due = bool(items or flags) and elapsed >= PERIODIC_AUDIT_SECONDS
    return {"seconds": seconds, "minutes": seconds // 60, "step_seconds": step, "idle": not signals,
            "actionable": bool(signals), "periodic_audit_due": periodic_audit_due,
            "overdue_development_investigations": investigations,
            "audit_interval_seconds": PERIODIC_AUDIT_SECONDS,
            "reason": ", ".join(signals) or (
                "periodic progress/stall audit" if items or flags
                else "no work signal since the previous heartbeat")}


def launch_fill(api, config, charter, captain_id, *, independent_final_head_review=False,
                charter_revision=None):
    """Reserve a bounded batch through the same atomic, replayable per-item admission."""
    observed = status(api, charter, captain_id)
    launches, errors = [], []
    for item_id in observed["pickup_candidates"][:observed["launch_deficit"]]:
        try:
            launches.append(launch(api, config, charter, captain_id, item_id,
                                   independent_final_head_review=independent_final_head_review,
                                   charter_revision=charter_revision))
        except (APIError, ShiftError, WorkspaceError, OSError) as error:
            errors.append({"item_id": item_id, "reason": str(error),
                           "recovery": "Reservation may have been accepted. Reconcile this item, its credential "
                                       "and full-nonce native inventory before retrying --fill."})
            break
    return {"outcome": "partial" if errors else "succeeded",
            "launches": launches, "errors": errors, "reserved_count": len(launches),
            "initial_launch_deficit": observed["launch_deficit"],
            "next_action": "Create/confirm returned sessions by full nonce, then re-read status and fill remaining capacity."}


def wake(api, charter, captain_id, *, config):
    from .issue_scout_client import scout_with_queue_effect

    workflow = prompt("captain")
    instructions = prompt("wake")
    current = api(f"/v1/captains/{_q(captain_id)}")
    open_work = _open_executions(api)
    legacy_waits = [item for item in open_work[0] if item["status"] == "waiting_for_input"
                    and (item["wait_reason"] or "").startswith(
                        f"Repository {item['repository_id']} is outside every live Captain's charter scope")]
    flags = api("/v1/flags")["flags"]
    upcoming = next_wake(api, charter, current, items=open_work[0], flags=flags)
    result = heartbeat(api, charter, captain_id, wake=True, config=config, current=current,
                       next_wake_seconds=upcoming["step_seconds"], include_launch=False, legacy_waits=legacy_waits)
    captain = result["captain"]
    result["next_wake"] = upcoming
    result["shift"] = shift_bounds(captain, charter, datetime.fromisoformat(captain["heartbeat_at"]))
    result["instructions"] = instructions
    result["reinforcement"] = {**captain["reinforcement"]}
    if result["reinforcement"]["due"]:
        result["reinforcement"]["workflow"] = workflow
        result["reinforcement"]["acknowledgement_arguments"] = [
            "shift", "ack-reinforcement", "--captain", captain_id,
            "--interval", str(result["reinforcement"]["interval"])]
    scout_status, scout_may_have_changed_work = scout_with_queue_effect(api, captain_id)
    result["issue_scout"] = scout_status
    latest_captain = api(f"/v1/captains/{_q(captain_id)}")
    stale_at = current.get("stale_at")
    crossed_stale_at = stale_at and datetime.fromisoformat(stale_at) <= datetime.fromisoformat(captain["heartbeat_at"])
    refresh_work = (latest_captain["state"] != "active" or current.get("pickup") != captain.get("pickup")
                    or captain.get("pickup") != latest_captain.get("pickup")
                    or current.get("live") != captain.get("live") or captain.get("live") != latest_captain.get("live")
                    or crossed_stale_at or legacy_waits or scout_may_have_changed_work)
    if refresh_work:
        open_work = _open_executions(api)
        flags = api("/v1/flags")["flags"]
    # Successful scout writes return the same status view, plus claim-only metadata.
    if "observation_error" in scout_status:
        scout_status = None
    else:
        scout_status = {key: value for key, value in scout_status.items() if key not in ("claim", "blocked_reason")}
    observed = status(api, charter, captain_id, captain=latest_captain, open_work=open_work, flags=flags,
                      issue_scout=scout_status)
    result["status"] = observed
    result["status_reuses_scheduling_observation"] = not refresh_work
    result.update({key: observed[key] for key in ("launch_deficit", "required_fill_action")})
    return result


def handoff(api, charter, captain_id, note, command):
    """Start ending this shift and say how to launch, or find, the successor Captain.

    The server names the successor after this Captain, so a rerun after a lost reply finds the chat
    it already launched instead of starting a second one. The kickoff names `command`, the concrete
    `phx shift` command, because a new chat can't know which command printed it.
    """
    ending = heartbeat(api, charter, captain_id, state="ending", handoff_note=note)
    captain = ending["captain"]
    successors = [api(f"/v1/captains/{_q(successor)}") for successor in captain["successors"]]
    return {
        **ending,
        "open_intents": captain["open_intents"],
        "successors": successors,
        "session_name": captain["successor_name"],
        "session_name_identity": "Launch nonce derived from the predecessor, not the new Captain's ID",
        "off_shift_instructions": prompt("forwarding"),
        "kickoff": (f"You succeed predecessor Phalanx Captain {captain_id}; that is not your Captain ID. "
                    f"In this chat, `phx shift` means `{command}`. "
                    f"On your first wake, run "
                    f"`phx shift start --session-ref <your native session ID> --parent {captain_id}`.\n\n"
                    + prompt("captain")),
    }
