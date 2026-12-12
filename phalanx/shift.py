"""`phx shift`: a Captain's commands on the direct path.

A Captain is an agent chat that launches and coordinates native worker sessions through its
runtime's session tools. It keeps no local state. This host holds only the shift configuration,
the charter and each item worktree's writer credential file; everything else is server state.
"""

from argparse import SUPPRESS, ArgumentParser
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

from .api_client import APIClient, APIError, quote_segment as _q
from .charter import ShiftError, delegated_intake, load_charter, load_config
from .work_cli import CREDENTIAL
from .file_lock import wait_file_lock
from .git import run_git
from .json_utils import print_json, write_json as _write_credential
from .muster import direct_config
from . import quota as quota_source
from .github import github_repository
from .workspaces import WorkspaceError, WorkspaceManager, git, status as workspace_status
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
LEGACY_BRIEFING_SERVER_REVISION = "3e7c7453c7fd51be42c15b7e01217c3a10894732"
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


def pickup_scope(api, charter, config=None):
    repositories = {repository: None for repository in charter["repositories"]}
    if config is not None:
        registered = _repositories(api)
        for repository in repositories:
            mapping = config["repositories"].get(repository)
            remote = registered.get(repository)
            if not mapping:
                repositories[repository] = f"Repository {repository} has no checkout mapping"
            elif not mapping.get("checkout") or not mapping.get("base_branch"):
                repositories[repository] = f"Repository {repository} mapping needs checkout and base_branch"
            elif remote is None:
                repositories[repository] = f"Repository {repository} is not registered"
            elif not config.get("session_workspace"):
                repositories[repository] = "Native session_workspace is not configured"
            else:
                try:
                    WorkspaceManager(Path(mapping["checkout"]), remote, Path(config["worktrees"])).verify_checkout()
                except WorkspaceError as error:
                    repositories[repository] = f"Checkout blocked: {error}"
    scope = {"repositories": repositories}
    # Provider scope for owner-set scoped dispatch pauses; account is optional operator config.
    if config is not None:
        for key in ("runtime", "account"):
            if config.get(key):
                scope[key] = config[key]
    return scope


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
              current=None, next_wake_seconds=None, include_launch=True):
    """Post a heartbeat with the charter's current revision. Omitted fields keep their last value.

    That includes the declared `next_wake_seconds`, which extends the server's staleness window;
    the server keeps the Captain live through that wake even when writers are open.
    """
    if current is None:
        current = api(f"/v1/captains/{_q(captain_id)}")
    if sessions is None:
        sessions = [{key: value for key, value in session.items() if key != "first_seen"}
                    for session in current["sessions"]]
    scope = pickup_scope(api, charter, config)
    body = {
        "charter_revision": charter["revision"],
        "wake_count": current["wake_count"] + int(wake),
        "state": state or current["state"],
        "focus": current["focus"] if focus is None else focus,
        "sessions": sessions,
        "handoff_note": current["handoff_note"] if handoff_note is None else handoff_note,
        "pickup": {**scope, "repositories": dict(scope["repositories"])},
    }
    # Native trust observations persist until the runtime explicitly confirms readiness.
    for repository, reason in current["pickup"]["repositories"].items():
        if reason and reason.startswith("Runtime blocked:") and repository in body["pickup"]["repositories"]:
            body["pickup"]["repositories"][repository] = reason
    for repository in repository_ready:
        if repository not in body["pickup"]["repositories"]:
            raise ShiftError(f"Repository {repository} is outside the charter")
        body["pickup"]["repositories"][repository] = scope["repositories"][repository]
    for repository, reason in repository_blocks:
        if repository not in body["pickup"]["repositories"]:
            raise ShiftError(f"Repository {repository} is outside the charter")
        body["pickup"]["repositories"][repository] = f"Runtime blocked: {reason}"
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
    """Flags, Captains and the charter's open items: what a wake reconciles."""
    items, observation_warnings = _open_executions(api) if open_work is None else open_work
    scope = set(charter["repositories"])
    scoped = sorted((_summary(item) for item in items if item["repository_id"] in scope),
                    key=lambda item: item["execution_id"])
    created_at = {item["id"]: item["created_at"] for item in items}
    excluded = len(items) - len(scoped)
    capacity = api("/v1/dispatch/settings")
    result = {
        "issue_scout": api("/v1/issue-scout") if issue_scout is None else issue_scout,
        "flags": api("/v1/flags")["flags"] if flags is None else flags,
        "captains": api("/v1/captains?limit=100")["captains"],
        "items": scoped,
        "excluded_items": excluded,
        "pickup_candidates": [item["item_id"] for item in sorted(
                                  scoped, key=lambda item: (("urgent", "normal", "low").index(item["priority"]),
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


def _briefing_captain(captain):
    if not captain:
        return None
    volatile = {"heartbeat_at", "stale_at", "wake_count", "next_wake_seconds"}
    return {key: value for key, value in captain.items() if key not in volatile}


def _briefing_snapshot(observed, charter):
    scout = observed["issue_scout"]
    last_pass = scout.get("last_pass") or {}
    settings = scout.get("settings") or {}
    capacity = {key: observed[key] for key in (
        "active_writers", "max_writers", "building_writers", "max_building_writers",
        "delivering_writers", "dispatch_paused", "dispatch_paused_scopes",
        "quota_pause_percent", "dispatch_quotas")}
    if isinstance(capacity["dispatch_quotas"], list):
        capacity["dispatch_quotas"] = [
            {key: value for key, value in quota.items() if key != "age_seconds"}
            for quota in capacity["dispatch_quotas"]]
    return {
        "authority_revision": charter["revision"],
        "repositories": sorted(charter["repositories"]),
        "items": [{key: value for key, value in item.items() if key != "wait_age_seconds"}
                  for item in observed["items"]],
        "flags": sorted(observed["flags"], key=lambda flag: (
            flag.get("kind", ""), flag.get("item_id", ""), flag.get("execution_id", ""),
            flag.get("captain_id", ""))),
        "pickup_candidates": sorted(observed["pickup_candidates"]),
        "issue_scout": {
            "settings_revision": settings.get("revision"),
            "enabled": settings.get("enabled"),
            "state": scout.get("state"),
            "last_pass": {key: last_pass.get(key) for key in
                          ("id", "state", "repository_id", "page", "failure_kind") if key in last_pass},
            "counts": scout.get("counts"),
            "observation_error": scout.get("observation_error"),
        },
        "captain": _briefing_captain(observed.get("captain")),
        "capacity": capacity,
        "excluded_items": observed["excluded_items"],
        "observation_warnings": observed["observation_warnings"],
    }


def _canonical_json(value):
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return re.sub(r"e([+-])0+(\d+)", r"e\1\2", encoded)


def _entity_changes(previous, current, key):
    old = {key(row): row for row in previous}
    new = {key(row): row for row in current}
    changes = []
    for identifier in sorted(old.keys() | new.keys(), key=_canonical_json):
        if old.get(identifier) == new.get(identifier):
            continue
        changes.append({"id": list(identifier), "change": "removed" if identifier not in new else
                        "added" if identifier not in old else "changed",
                        **({"current": new[identifier]} if identifier in new else {})})
    return changes


def _briefing_delta(previous, current, expected_revision):
    if not isinstance(previous, dict) or previous.get("authority_revision") != current["authority_revision"]:
        return None, "authority or cursor changed"
    required = ("repositories", "items", "flags", "pickup_candidates", "issue_scout", "captain",
                "capacity", "excluded_items", "observation_warnings")
    if any(key not in previous for key in required):
        return None, "acknowledged cursor is incomplete; full reconciliation required"
    if previous["repositories"] != current["repositories"]:
        return None, "authority repository scope changed"
    old_items = {item["execution_id"]: item for item in previous.get("items", [])}
    new_items = {item["execution_id"]: item for item in current["items"]}
    changes = []
    for execution_id in sorted(old_items.keys() | new_items.keys()):
        old, new = old_items.get(execution_id), new_items.get(execution_id)
        if old == new:
            continue
        if old and new and new["version"] < old["version"]:
            return None, f"out-of-order execution revision: {execution_id}"
        if old and new and new["version"] > old["version"] + 1:
            return None, f"execution revision gap: {execution_id}"
        changes.append({"id": execution_id,
                        "change": "removed" if new is None else "added" if old is None else "changed",
                        **({"current": new} if new else {})})
    flag_identity = lambda flag: tuple(flag.get(key) for key in
                                       ("kind", "item_id", "execution_id", "captain_id"))
    flag_changes = _entity_changes(previous.get("flags", []), current["flags"], flag_identity)
    changed = {}
    for key in ("pickup_candidates", "issue_scout", "captain", "capacity", "excluded_items",
                "observation_warnings"):
        if previous.get(key) != current[key]:
            changed[key] = current[key]
    return {
        "base_revision": expected_revision,
        "authority_revision": current["authority_revision"],
        "items": changes,
        "flags": flag_changes,
        "changed": changed,
        "change_count": len(changes) + len(flag_changes) + len(changed),
        "full_reconciliation": False,
    }, None


def prepare_briefing(api, charter, captain_id, *, canary=False, observed=None):
    state = api(f"/v1/captains/{_q(captain_id)}/briefing")
    if observed is None:
        observed = status(api, charter, captain_id)
    def finish(result):
        result.update(_launch_obligation(observed, captain_id))
        return result

    snapshot = _briefing_snapshot(observed, charter)
    snapshot_json = _canonical_json(snapshot)
    digest = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
    acknowledged_revision = state["acknowledged_revision"]
    pending = state.get("pending")
    full_reason = None
    delta = None
    if observed["observation_warnings"]:
        full_reason = "; ".join(observed["observation_warnings"])
    elif not state.get("acknowledged_snapshot"):
        full_reason = "new Captain or missing acknowledged cursor"
    elif state.get("acknowledged_authority_revision") != charter["revision"]:
        full_reason = "current authority revision changed"
    elif pending:
        if pending.get("snapshot_digest") != digest or pending.get("authority_revision") != charter["revision"]:
            full_reason = "pending delivery differs from current observation"
        elif not canary and not pending.get("full_reconciliation"):
            full_reason = "incremental delivery disabled outside an approved canary"
        else:
            staged = api(f"/v1/captains/{_q(captain_id)}/briefing", method="PUT", body={
                "expected_revision": acknowledged_revision,
                "authority_revision": charter["revision"],
                "snapshot_digest": digest, "snapshot": snapshot,
                "payload": pending.get("payload", {}),
                "full_reconciliation": pending.get("full_reconciliation", False),
            })
            return finish(_briefing_result(staged, captain_id, canary,
                                    status_bytes=len(_canonical_json(observed).encode("utf-8")),
                                    audit_status=observed if canary else None))
    else:
        if not canary:
            full_reason = "incremental delivery disabled outside an approved canary"
        else:
            previous = state.get("acknowledged_snapshot")
            delta, full_reason = _briefing_delta(previous, snapshot, acknowledged_revision)
            if delta is not None:
                delta_json = _canonical_json(delta)
                if (len(delta["items"]) > 25 or len(delta["flags"]) > 25
                        or len(delta_json.encode("utf-8")) > 16_384):
                    full_reason = "incremental output exceeds the bounded briefing limit"
    full = full_reason is not None
    if full:
        payload = {
            "authority_revision": charter["revision"],
            "full_reconciliation": True,
            "reason": full_reason,
            "counts": {"open_items": len(snapshot["items"]), "flags": len(snapshot["flags"]),
                       "pickup_candidates": len(snapshot["pickup_candidates"])},
            "next_action": "Run phx shift status --captain and reconcile every returned item and flag before acknowledging.",
        }
    elif delta["change_count"] == 0:
        payload = {"authority_revision": charter["revision"], "full_reconciliation": False,
                   "change_count": 0, "unchanged": True}
    else:
        payload = delta
    staged = api(f"/v1/captains/{_q(captain_id)}/briefing", method="PUT", body={
        "expected_revision": acknowledged_revision, "authority_revision": charter["revision"],
        "snapshot_digest": digest, "snapshot": snapshot, "payload": payload,
        "full_reconciliation": full,
    })
    return finish(_briefing_result(staged, captain_id, canary, len(snapshot_json.encode("utf-8")),
                            status_bytes=len(_canonical_json(observed).encode("utf-8")),
                            audit_status=observed if canary else None))


def _briefing_result(staged, captain_id, canary, snapshot_bytes=None, *, status_bytes=None, audit_status=None):
    result = dict(staged)
    result["mode"] = "canary" if canary else "observe"
    result["supported"] = True
    briefing = result.get("briefing")
    if briefing:
        result["full_reconciliation"] = briefing["full_reconciliation"]
        result["revision"] = briefing["revision"]
        result["authority_revision"] = briefing["authority_revision"]
        result["snapshot_digest"] = briefing["snapshot_digest"]
        result["briefing_bytes"] = len(_canonical_json(briefing["payload"]).encode("utf-8"))
        result["change_count"] = briefing["payload"].get("change_count")
        if status_bytes is not None:
            result["status_snapshot_bytes"] = status_bytes
        if snapshot_bytes is not None:
            result["snapshot_bytes"] = snapshot_bytes
        if audit_status is not None:
            result["audit_status"] = audit_status
        result["acknowledgement_arguments"] = [
            "shift", "briefing-ack", "--captain", captain_id,
            "--revision", str(briefing["revision"]), "--snapshot-digest", briefing["snapshot_digest"],
        ]
    else:
        result["full_reconciliation"] = False
        result["authority_revision"] = staged.get("authority_revision")
        result["revision"] = staged.get("revision")
        result["unchanged"] = True
        result["briefing_bytes"] = 0
        result["change_count"] = 0
        if status_bytes is not None:
            result["status_snapshot_bytes"] = status_bytes
        if snapshot_bytes is not None:
            result["snapshot_bytes"] = snapshot_bytes
        if audit_status is not None:
            result["audit_status"] = audit_status
    return result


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
    if repository not in charter["repositories"]:
        raise ShiftError(f"Repository {repository} is outside the charter")
    writer_authority = {
        "charter_revision": charter["revision"],
        "repository": repository,
        "independent_final_head_review": "required" if independent_final_head_review else "unspecified",
    }
    execution = item["execution"]
    if replaces is None and execution["state"]["status"] == "queued":
        decision = api(f"/v1/operator/items/{_q(item_id)}")["item"]["pickup"]
        if decision and not decision["eligible"]:
            raise ShiftError(decision["reason"])
        if decision and captain_id not in decision["captain_ids"]:
            raise ShiftError("This Captain's scope, repository readiness or a scoped dispatch pause excludes pickup")
    mapping = config["repositories"].get(repository)
    if not mapping:
        raise ShiftError(f"Repository {repository} has no checkout mapping")
    remote = _repositories(api).get(repository)
    if remote is None:
        raise ShiftError(f"Repository {repository} is not registered")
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
    scope = set(charter["repositories"])
    if items is None:
        items, warnings = _open_executions(api)
        for warning in warnings:
            logging.getLogger(__name__).warning("%s", warning)
    items = [item for item in items if item["repository_id"] in scope]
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


def wake(api, charter, captain_id, *, config, canary=False, legacy_server_revision=None):
    from .issue_scout_client import scout_with_queue_effect

    if legacy_server_revision not in (None, LEGACY_BRIEFING_SERVER_REVISION):
        raise ShiftError("Unsupported --legacy-server-revision; select only after a fresh deployment/source check")
    if legacy_server_revision and canary:
        raise ShiftError("--canary cannot be used with legacy server compatibility")

    workflow = prompt("captain")
    instructions = prompt("wake")
    current = api(f"/v1/captains/{_q(captain_id)}")
    open_work = _open_executions(api)
    flags = api("/v1/flags")["flags"]
    upcoming = next_wake(api, charter, current, items=open_work[0], flags=flags)
    result = heartbeat(api, charter, captain_id, wake=True, config=config, current=current,
                       next_wake_seconds=upcoming["step_seconds"], include_launch=False)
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
    if (captain["state"] != "active" or current.get("pickup") != captain.get("pickup")
            or current.get("live") != captain.get("live")
            or scout_may_have_changed_work):
        # Reconcile pickup after scope/liveness changes or a scout page that may have admitted work.
        open_work = _open_executions(api)
        flags = api("/v1/flags")["flags"]
    # Successful scout writes return the same status view, plus claim-only metadata.
    if "observation_error" in scout_status:
        scout_status = None
    else:
        scout_status = {key: value for key, value in scout_status.items() if key not in ("claim", "blocked_reason")}
    observed = status(api, charter, captain_id, captain=captain, open_work=open_work, flags=flags,
                      issue_scout=scout_status)
    if legacy_server_revision:
        result["briefing"] = {
            "supported": False,
            "mode": "legacy",
            "full_reconciliation": True,
            "legacy_status": observed,
            "reason": "Operator asserted a legacy server revision; no briefing was staged or acknowledged.",
        }
    else:
        result["briefing"] = prepare_briefing(api, charter, captain_id, canary=canary, observed=observed)
    briefing = result["briefing"]
    result.update(_launch_obligation(briefing["legacy_status"], captain_id) if legacy_server_revision
                  else {key: briefing[key] for key in ("launch_deficit", "required_fill_action")})
    wake_reasons = []
    if result["launch_deficit"]:
        wake_reasons.append("required capacity fill before other coordination")
    if briefing.get("full_reconciliation"):
        wake_reasons.append("full reconciliation required")
    elif briefing.get("change_count", 0):
        wake_reasons.append("actionable briefing changes")
    if upcoming["actionable"]:
        wake_reasons.append(f"actionable control-plane signal: {upcoming['reason']}")
    if upcoming["periodic_audit_due"]:
        wake_reasons.append("periodic progress/stall audit due")
    if upcoming["overdue_development_investigations"]:
        wake_reasons.append("overdue development investigation and follow-through required")
    if result["shift"]["handoff_due"]:
        wake_reasons.append("shift rotation due: " + ", ".join(result["shift"]["handoff_due"]))
    if result["reinforcement"]["due"]:
        wake_reasons.append("reinforcement due")
    result["wake_gate"] = {
        "model_action_required": bool(wake_reasons),
        "reasons": wake_reasons or ["no actionable change; retain the scheduled wake"],
    }
    return result


def acknowledge_briefing(api, captain_id, revision, snapshot_digest):
    return api(f"/v1/captains/{_q(captain_id)}/briefing/ack", method="POST",
               body={"revision": revision, "snapshot_digest": snapshot_digest})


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
    if (not revision.get("head") or state.get("candidate") != revision["head"]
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


def _archive_preservation(path, fallback_branch, *, merge_commit=None, target_branch=None):
    revision = _archive_local_revision(path)
    branch = revision[0]
    if not git(path, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip():
        if not fallback_branch:
            raise WorkspaceError(f"Origin branch {branch} is absent; use --item to identify its base")
        branch = fallback_branch
        git(path, "check-ref-format", f"refs/heads/{branch}")
    ref = f"refs/remotes/origin/{branch}"
    git(path, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{ref}")
    unpushed = git(path, "--no-replace-objects", "rev-list", "HEAD", "--not", ref).strip()
    if unpushed:
        raise WorkspaceError(f"Worktree has commits not pushed to origin/{branch}: {path}")
    if merge_commit is not None:
        git(path, "check-ref-format", f"refs/heads/{target_branch}")
        target = f"refs/remotes/origin/{target_branch}"
        if target != ref:
            git(path, "fetch", "--quiet", "origin", f"+refs/heads/{target_branch}:{target}")
        if git(path, "--no-replace-objects", "rev-list", merge_commit, "--not", target).strip():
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
            mapping = config["repositories"][repository]
            remote = _repositories(api).get(repository)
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
            merge = completed[2] if completed is not None and workspace.head != completed[1] else None
            _archive_preservation(path, fallback, merge_commit=merge,
                                  target_branch=base if completed is not None else None)
    except WorkspaceError as error:
        record = archive_result(api, session_id, "blocked", str(error), reported_by)
        return {"can_archive": False, **record}
    return {"can_archive": True, "session_id": session_id,
            "reason": "Commits are preserved on origin and worktree is clean" if worktree else "No worktree to remove"}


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


def _writer_route(args, suffix=""):
    return f"/v1/items/{_q(args.item)}/executions/{_q(args.execution)}/writer{suffix}"


def add_shift_command(commands):
    # --config is accepted before or after the action. The action's copy only overrides when given.
    shared = ArgumentParser(add_help=False)
    shared.add_argument("--config", type=Path, default=SUPPRESS, help="shift config JSON")
    shared.add_argument("--home", default=SUPPRESS, help="existing muster directory")
    shift = commands.add_parser("shift", help="a Captain's commands on the direct path (runner token)")
    shift.add_argument("--config", type=Path, default=os.environ.get("PHALANX_SHIFT_CONFIG"),
                       help="shift config JSON (default: PHALANX_SHIFT_CONFIG)")
    shift.add_argument("--home", help="existing muster directory (otherwise PHALANX_HOME or user locator)")
    actions = shift.add_subparsers(dest="shift_command", required=True)
    show = actions.add_parser("prompt", parents=[shared], help="print a canonical operating prompt")
    show.add_argument("name", choices=["captain", "keeper", "worker", "report-probe", "intake", "forwarding",
                                       "hygiene", "cleanup", "context", "wake"])
    actions.add_parser("charter", parents=[shared], help="validate the charter and show its revision")
    wake_up = actions.add_parser("wake", parents=[shared],
                                 help="heartbeat and print a briefing, with canonical reinforcement when due")
    wake_up.add_argument("--captain", required=True)
    wake_up.add_argument("--canary", action="store_true",
                         help="use the revisioned briefing during an operator-approved bounded canary")
    wake_up.add_argument("--legacy-server-revision", choices=[LEGACY_BRIEFING_SERVER_REVISION],
                         help="operator assertion after a fresh source check; does not verify the active server")
    briefing = actions.add_parser("briefing", parents=[shared], help="prepare or replay the current briefing")
    briefing.add_argument("--captain", required=True)
    briefing.add_argument("--canary", action="store_true",
                          help="use the revisioned briefing during an operator-approved bounded canary")
    briefing_ack = actions.add_parser("briefing-ack", parents=[shared],
                                      help="acknowledge a briefing actually read and reconciled")
    briefing_ack.add_argument("--captain", required=True)
    briefing_ack.add_argument("--revision", required=True, type=int)
    briefing_ack.add_argument("--snapshot-digest", required=True)
    acknowledge = actions.add_parser("ack-reinforcement", parents=[shared],
                                      help="acknowledge the reinforcement interval actually read")
    acknowledge.add_argument("--captain", required=True)
    acknowledge.add_argument("--interval", required=True, type=int)
    begin = actions.add_parser("start", parents=[shared], help="register this chat as a Captain")
    begin.add_argument("--session-ref", required=True, help="this chat's native session ID or link")
    begin.add_argument("--parent", help="the Captain that launched this one")
    beat = actions.add_parser("heartbeat", parents=[shared], help="re-read the charter and heartbeat")
    beat.add_argument("--captain", required=True)
    beat.add_argument("--wake", action="store_true", help="count this heartbeat as a wake")
    beat.add_argument("--compaction-count", type=int,
                      help="native session's cumulative successful compactions; omit if unavailable")
    beat.add_argument("--state", choices=["active", "ending", "ended"])
    beat.add_argument("--focus", nargs="*", help="item IDs this wake acts on")
    beat.add_argument("--session", nargs=2, action="append", dest="sessions", metavar=("ID", "NAME"),
                      help="a visible Phalanx session; repeat for each")
    beat.add_argument("--session-writer", nargs=2, action="append", metavar=("ID", "NONCE"),
                      help="a reported session's full writer nonce, verified from its kickoff; repeat for each")
    beat.add_argument("--session-availability", nargs=2, action="append", metavar=("ID", "STATE"),
                      help="explicit native lookup result: present, missing or deleted; requires --session")
    beat.add_argument("--no-sessions", action="store_true", help="report that no such session is visible")
    beat.add_argument("--handoff-note")
    beat.add_argument("--repository-blocked", nargs=2, action="append", metavar=("REPOSITORY", "REASON"),
                      help="record a native trust/readiness blocker until explicitly cleared")
    beat.add_argument("--repository-ready", action="append", metavar="REPOSITORY",
                      help="clear a runtime blocker after native verification")
    show_status = actions.add_parser("status", parents=[shared], help="flags, Captains and the charter's open items")
    show_status.add_argument("--captain", help="also read this Captain, including ended-writer cleanup")
    context = actions.add_parser("context", parents=[shared], help="read-only Captain context checkpoint advice")
    context.add_argument("--captain", required=True)
    context.add_argument("--session-ref", required=True, help="exact native Captain session measured")
    context.add_argument("--used-tokens", type=int, help="native working-context tokens; omit if unavailable")
    context.add_argument("--runtime-method", choices=["native", "operator"],
                         help="verified native tool or operator UI command; omit if unavailable")
    context.add_argument("--canary", action="store_true", help="advise under an operator-approved bounded canary")
    actions.add_parser("current", parents=[shared],
                       help="resolve the unique live active Captain and native session binding")
    intake = actions.add_parser("intake", parents=[shared],
                                help="admit runtime-verified owner-delegated work (also needs owner token)")
    intake.add_argument("--captain", required=True)
    intake.add_argument("--source-session", required=True, help="actual runtime sender, not a quoted identity")
    intake.add_argument("--request-id", required=True, help="stable identity retained across identical retries")
    intake.add_argument("--file", type=Path, required=True, help="ordinary intake payload JSON")
    intake.add_argument("--existing-item", help="reuse verified matching previously admitted work; never rerun it")
    act = actions.add_parser("action", parents=[shared], help="record an action on the item's timeline")
    act.add_argument("--captain", required=True)
    act.add_argument("--item", required=True)
    act.add_argument("--action", required=True, help="what you did, for example `launched` or `replaced`")
    act.add_argument("--reason", required=True)
    end = actions.add_parser("handoff", parents=[shared],
                             help="start ending this shift and get the successor's name and kickoff")
    end.add_argument("--captain", required=True)
    end.add_argument("--note", required=True, help="what your successor needs to know")
    retire = actions.add_parser("retire-reconciler", parents=[shared],
                                help="forget a decommissioned reconciler's heartbeat")
    retire.add_argument("runner_id")
    check = actions.add_parser("archive-check", parents=[shared],
                               help="check local work before using runtime session tools to archive")
    check.add_argument("--session", required=True)
    check.add_argument("--by", required=True, help="reporting native session ID")
    location = check.add_mutually_exclusive_group(required=True)
    location.add_argument("--item")
    location.add_argument("--worktree", type=Path)
    location.add_argument("--no-worktree", action="store_true")
    archived = actions.add_parser("archive-result", parents=[shared],
                                  help="record a runtime archive result, without invoking the runtime")
    archived.add_argument("--session", required=True)
    archived.add_argument("--by", required=True, help="reporting native session ID")
    archived.add_argument("--outcome", required=True, choices=["archived", "refused", "blocked"])
    archived.add_argument("--reason", required=True)
    start_writer = actions.add_parser("launch", parents=[shared],
                                      help="prepare an item's worktree and register its writer intent")
    start_writer.add_argument("--captain", required=True)
    selection = start_writer.add_mutually_exclusive_group(required=True)
    selection.add_argument("--item")
    selection.add_argument("--fill", action="store_true",
                           help="reserve eligible items up to both capacity limits in one batch")
    start_writer.add_argument("--independent-final-head-review", action="store_true",
                              help="project the current charter's required independent NON-AUTHOR exact-head review")
    start_writer.add_argument("--charter-revision",
                              help="pin the validated charter used to project review requirements")
    start_writer.add_argument("--replaces", metavar="WRITER",
                              help="replace this open writer, attesting that its session is stopped")
    for name, help_text in (("writer", "confirm a launched session or report its state"),
                            ("withdraw", "end a writer whose session is stopped or never launched")):
        action = actions.add_parser(name, parents=[shared], help=help_text)
        for option in ("--captain", "--item", "--execution", "--writer"):
            action.add_argument(option, required=True)
    writer = actions.choices["writer"]
    writer.add_argument("--session-id", help="the launched native session's ID (confirms the launch)")
    writer.add_argument("--session-url")
    writer.add_argument("--state", choices=["busy", "idle", "stopped", "error"])
    writer.add_argument("--abandon", action="store_true",
                        help="hand this unconfirmed intent to any live Captain")
    withdraw = actions.choices["withdraw"]
    withdraw.add_argument("--reason", required=True)
    withdraw.add_argument("--stopped", action="store_true", help="attest that the session is stopped")
    withdraw.add_argument("--exhaustion-signal", choices=EXHAUSTION_SIGNALS,
                          help="the provider's verbatim quota or rate-limit code; requeues the attempt and pauses "
                               "the writer's runtime/account (requires --stopped and --exhaustion-evidence)")
    withdraw.add_argument("--exhaustion-evidence", help="the provider's error message for --exhaustion-signal")
    withdraw.add_argument("--resume-at", help="the provider's RFC3339 reset time, when reported")
    usage = actions.add_parser("usage", parents=[shared],
                               help="observe a bound writer's usage, including after delivery")
    for option in ("--captain", "--item", "--execution", "--writer"):
        usage.add_argument(option, required=True)
    usage.add_argument("--file", type=Path, required=True, help="allowlisted cumulative snapshot JSON")
    quota = actions.add_parser("quota", parents=[shared],
                               help="report this Captain's provider quota from a verified source, or that none exists")
    quota.add_argument("--captain", required=True)
    source = quota.add_mutually_exclusive_group(required=True)
    source.add_argument("--codex-app-server", action="store_true",
                        help="read account/rateLimits/read through the local codex app-server")
    source.add_argument("--codex-rate-limits", type=Path, metavar="FILE",
                        help="a recorded Codex account/rateLimits/read result JSON")
    source.add_argument("--copilot-quota", type=Path, metavar="FILE",
                        help="a recorded Copilot SDK account.getQuota result JSON")
    source.add_argument("--unavailable", metavar="REASON",
                        help="report that this runtime exposes no supported quota source")


def _heartbeat_command(api, config, charter, args):
    if args.no_sessions and (args.sessions or args.session_writer or args.session_availability):
        raise ShiftError("Pass --session or --no-sessions, not both")
    sessions = [] if args.no_sessions else args.sessions and [
        {"id": session_id, "name": name, "runtime": config["runtime"]} for session_id, name in args.sessions]
    by_id = {session["id"]: session for session in sessions or []}
    for session_id, nonce in args.session_writer or []:
        if session_id not in by_id:
            raise ShiftError("--session-writer requires a matching --session")
        by_id[session_id]["writer_nonce"] = nonce
    for session_id, availability in args.session_availability or []:
        if session_id not in by_id or availability not in ("present", "missing", "deleted"):
            raise ShiftError("--session-availability requires a matching --session and present, missing or deleted")
        by_id[session_id]["availability"] = availability
    return heartbeat(api, charter, args.captain, wake=args.wake, state=args.state,
                     focus=args.focus, sessions=sessions, handoff_note=args.handoff_note,
                     compaction_count=args.compaction_count, config=config,
                     repository_blocks=args.repository_blocked or (),
                     repository_ready=args.repository_ready or ())


def _usage_command(api, args):
    snapshot = json.loads(args.file.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict):
        raise ValueError("The usage file must hold a JSON object")
    route = (f"/v1/items/{_q(args.item)}/executions/{_q(args.execution)}"
             f"/writers/{_q(args.writer)}/usage")
    return api(route, body={"captain_id": args.captain, "snapshot": snapshot})


# Provider codes that prove quota or rate-limit exhaustion; see docs/work-items.md.
EXHAUSTION_SIGNALS = ("codex_error_info:usageLimitExceeded", "session_error_type:quota", "session_error_type:rate_limit")


def _withdraw_command(api, args):
    body = {"captain_id": args.captain, "writer_id": args.writer, "reason": args.reason, "stopped": args.stopped}
    if args.exhaustion_signal or args.exhaustion_evidence or args.resume_at:
        if not (args.exhaustion_signal and args.exhaustion_evidence and args.stopped):
            raise ShiftError("Exhaustion needs --exhaustion-signal, --exhaustion-evidence and --stopped")
        body["exhaustion"] = {"signal": args.exhaustion_signal, "evidence": args.exhaustion_evidence,
                              **({"resume_at": args.resume_at} if args.resume_at else {})}
    return api(_writer_route(args, "/withdraw"), body=body)


def _quota_command(api, config, args):
    if args.codex_app_server:
        snapshot = quota_source.collect_codex()
    elif args.codex_rate_limits or args.copilot_quota:
        path = args.codex_rate_limits or args.copilot_quota
        # A saved result was observed when it was written, not when it is reported.
        observed_at = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        normalize = quota_source.codex_rate_limits if args.codex_rate_limits else quota_source.copilot_account_quota
        snapshot = normalize(json.loads(path.read_text(encoding="utf-8-sig")), observed_at=observed_at)
    else:
        snapshot = quota_source.unavailable(quota_source.provider_for(config["runtime"]), args.unavailable)
    return api(f"/v1/captains/{_q(args.captain)}/quota", body=snapshot, method="PUT")


def _writer_command(api, args):
    body = {"captain_id": args.captain, "writer_id": args.writer}
    for field, value in (("session_id", args.session_id), ("session_url", args.session_url),
                         ("state", args.state)):
        if value is not None:
            body[field] = value
    if args.abandon:
        body["abandon"] = True
    return api(_writer_route(args), body=body, method="PATCH")


def run_shift(args):
    if args.shift_command == "launch" and args.fill and args.replaces:
        raise ShiftError("--fill cannot replace writers; recover each existing writer explicitly")
    if args.shift_command == "prompt":
        print(prompt(args.name))
        return
    home = None
    if args.config is None or args.home is not None:
        home, args.config = direct_config("shift", args.home)
    config = load_config(args.config, home=home)
    charter = load_charter(config)
    if args.shift_command == "charter":
        result = charter
    elif args.shift_command == "intake":
        runner_token = os.environ.get("PHALANX_RUNNER_TOKEN")
        owner_token = os.environ.get("PHALANX_OWNER_TOKEN")
        if not runner_token or not owner_token:
            raise ShiftError("Delegated intake needs configured runner and owner credentials; never borrow a writer token")
        result = delegated_intake(
            APIClient(config["base_url"], runner_token).call,
            APIClient(config["base_url"], owner_token).call, config, charter,
            args.captain, args.source_session, args.request_id,
            json.loads(args.file.read_text(encoding="utf-8-sig")), existing_item=args.existing_item)
    else:
        token = os.environ.get("PHALANX_RUNNER_TOKEN")
        if not token:
            raise ShiftError("Set PHALANX_RUNNER_TOKEN for Captain commands")
        api = APIClient(config["base_url"], token).call
        handlers = {
            "wake": lambda: wake(api, charter, args.captain, config=config, canary=args.canary,
                                 legacy_server_revision=args.legacy_server_revision),
            "briefing": lambda: prepare_briefing(api, charter, args.captain, canary=args.canary),
            "briefing-ack": lambda: acknowledge_briefing(api, args.captain, args.revision,
                                                         args.snapshot_digest),
            "ack-reinforcement": lambda: api(f"/v1/captains/{_q(args.captain)}/reinforcement",
                                            method="PUT", body={"interval": args.interval}),
            "start": lambda: start(api, charter, args.session_ref, args.parent, runtime=config["runtime"], config=config),
            "heartbeat": lambda: _heartbeat_command(api, config, charter, args),
            "status": lambda: {**status(api, charter, args.captain),
                               "dashboard_url": config["base_url"].rstrip("/") + "/operator/"},
            "context": lambda: context_advice(api, charter, args.captain,
                session_reference(args.session_ref, config["runtime"]), used_tokens=args.used_tokens,
                runtime_method=args.runtime_method, canary=args.canary),
            "current": lambda: api("/v1/captains/current"),
            "action": lambda: api(f"/v1/items/{_q(args.item)}/captain-actions", body={
                "captain_id": args.captain, "action": args.action, "reason": args.reason}),
            "handoff": lambda: handoff(api, charter, args.captain, args.note,
                config.get("shift_command") or f"python -m phalanx shift --config {Path(args.config).resolve()}"),
            "retire-reconciler": lambda: api(f"/v1/reconcilers/{_q(args.runner_id)}", method="DELETE"),
            "archive-check": lambda: archive_check(api, config, charter, args.session, args.by,
                item_id=args.item, worktree=args.worktree, no_worktree=args.no_worktree),
            "archive-result": lambda: archive_result(api, args.session, args.outcome, args.reason, args.by),
            "launch": lambda: launch_fill(api, config, charter, args.captain,
                independent_final_head_review=args.independent_final_head_review, charter_revision=args.charter_revision)
                if args.fill else launch(api, config, charter, args.captain, args.item, replaces=args.replaces,
                independent_final_head_review=args.independent_final_head_review, charter_revision=args.charter_revision),
            "usage": lambda: _usage_command(api, args),
            "quota": lambda: _quota_command(api, config, args),
            "writer": lambda: _writer_command(api, args),
            "withdraw": lambda: _withdraw_command(api, args),
        }
        result = handlers[args.shift_command]()
    print_json(result)
