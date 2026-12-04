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
import os
from pathlib import Path
import re
import secrets
from string import Template
import tomllib
import unicodedata
from urllib.parse import urlencode

from .api_client import APIClient, quote_segment as _q
from .work_cli import CREDENTIAL
from .git import run_git
from .json_utils import print_json, write_json as _write_credential
from .intake_models import Intake
from .pr_models import github_repository
from .workspaces import WorkspaceError, WorkspaceManager, git, status as workspace_status
from .display_text import reason_text, short_title
from .session_links import session_reference
from .transitions import item_branch

CHARTER_LISTS = ("repositories", "allowed_actions", "escalate", "stop_when")
# Elapsed-time rotation. Actual degradation remains an independent reason to hand off.
SHIFT_DEFAULTS = {"max_hours": 24}
# Owner-set idle wake backoff (decisions.md); any work signal returns to the first step.
WAKE_STEPS_SECONDS = (300, 600, 1800, 3600, 7200)
REINFORCEMENT_SECONDS = 90 * 60
# A launch's staged intent. It becomes the live credential once the server accepts its nonce.
PENDING = "phalanx-writer.pending.json"
# The canonical project link in the worker PR-description footer; `pr_footer_url` overrides it.
DEFAULT_PR_FOOTER_URL = "https://github.com/caltseng/phalanx"


class ShiftError(ValueError):
    pass


def load_config(path, *, home=None):
    if path is None:
        raise ShiftError("Pass --config or set PHALANX_SHIFT_CONFIG")
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ShiftError(f"Shift config {path} must be a JSON object")
    if home is not None:
        expected = home / "charter.toml"
        charter = config.get("charter", "charter.toml")
        if not isinstance(charter, str) or not charter.strip():
            raise ShiftError(f"Discovered shift config must use muster charter {expected}")
        configured = Path(charter)
        if not configured.is_absolute():
            configured = home / configured
        if configured.resolve() != expected.resolve():
            raise ShiftError(f"Discovered shift config must use muster charter {expected}")
        config["charter"] = str(expected)
    missing = [key for key in ("base_url", "repositories", "charter", "worktrees", "runtime")
               if key not in config or (key != "repositories" and not config[key])]
    if missing:
        raise ShiftError(f"Shift config {path} needs {', '.join(missing)}")
    if not isinstance(config["repositories"], dict):
        raise ShiftError("Shift config repositories must map repository IDs to checkout settings")
    for repository, mapping in config["repositories"].items():
        if "checks_environment" in mapping:
            environment = mapping["checks_environment"]
            if not isinstance(environment, str) or not environment.strip():
                raise ShiftError(f"Repository {repository} checks_environment must be non-empty text")
    if "pr_footer_url" in config and not (
            isinstance(config["pr_footer_url"], str)
            and re.fullmatch(r"https?://[^\s()<>\[\]`]+", config["pr_footer_url"])):
        raise ShiftError("Shift config pr_footer_url must be an http(s) URL without spaces or Markdown delimiters")
    return config


def _git_tree(path):
    result = run_git(path, "rev-parse", "--is-inside-work-tree", check=False, error=ShiftError)
    return result.returncode == 0 and result.stdout.strip() == b"true"


def load_charter(config):
    """Read and validate the charter. Its revision is the SHA-256 of the file's bytes."""
    path = Path(config["charter"]).resolve()
    data = path.read_bytes()
    guarded = [Path(mapping["checkout"]).resolve() for mapping in config["repositories"].values()
               if mapping.get("checkout")]
    guarded.append(Path(config["worktrees"]).resolve())
    if any(path.is_relative_to(root) for root in guarded) or _git_tree(path.parent):
        raise ShiftError(f"The charter {path} must live outside every checkout, worktree and Git repository")
    try:
        charter = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ShiftError(f"The charter {path} is not valid TOML: {error}") from None
    unknown = set(charter) - {"goal", "notes", "shift", "intake_delegations", *CHARTER_LISTS}
    if unknown:
        raise ShiftError(f"Unknown charter settings: {', '.join(sorted(unknown))}")
    for key in ("goal", "notes"):
        if (key == "goal" or key in charter) and not (isinstance(charter.get(key), str) and charter[key].strip()):
            raise ShiftError(f"Charter {key} must be non-empty text")
    for key in CHARTER_LISTS:
        value = charter.get(key)
        if not (isinstance(value, list) and value
                and all(isinstance(entry, str) and entry.strip() for entry in value)):
            raise ShiftError(f"Charter {key} must be a non-empty list of text")
    shift = charter.get("shift", {})
    if not isinstance(shift, dict) or set(shift) - set(SHIFT_DEFAULTS) or not all(
            type(value) is int and value > 0 for value in shift.values()):
        raise ShiftError("Charter [shift] takes a positive integer max_hours")
    delegations = charter.get("intake_delegations", [])
    if not isinstance(delegations, list):
        raise ShiftError("Charter intake_delegations must be an array of tables")
    sources = set()
    for delegation in delegations:
        fields = {"session_ref", "scope", "repositories", "targets", "publication_modes", "target_branches"}
        if not isinstance(delegation, dict) or set(delegation) != fields:
            raise ShiftError("Each intake delegation needs exactly " + ", ".join(sorted(fields)))
        for field in ("session_ref", "scope"):
            if not isinstance(delegation[field], str) or not delegation[field].strip():
                raise ShiftError(f"Intake delegation {field} must be non-empty text")
        for field in fields - {"session_ref", "scope"}:
            values = delegation[field]
            if not isinstance(values, list) or not values or not all(
                    isinstance(value, str) and value.strip() for value in values):
                raise ShiftError(f"Intake delegation {field} must be a non-empty list of text")
        if not set(delegation["repositories"]) <= set(charter["repositories"]):
            raise ShiftError("Intake delegation repositories must be inside the charter")
        if not set(delegation["targets"]) <= {"report", "ready_for_check_in", "checked_in"}:
            raise ShiftError("Intake delegation has an invalid target")
        if not set(delegation["publication_modes"]) <= {"ready", "draft"}:
            raise ShiftError("Intake delegation has an invalid publication mode")
        source = session_reference(delegation["session_ref"], config["runtime"])
        if source in sources:
            raise ShiftError("Intake delegation session_ref must be unique")
        sources.add(source)
        delegation["session_ref"] = source
    return {**charter, "shift": {**SHIFT_DEFAULTS, **shift},
            "revision": hashlib.sha256(data).hexdigest(),
            "path": str(path)}


def delegated_intake(api, owner_api, config, charter, captain_id, source, request_id, payload,
                     *, existing_item=None):
    """Apply owner charter scope to a runtime-verified relay, not to claimed user provenance."""
    source = session_reference(source, config["runtime"])
    delegation = next((entry for entry in charter.get("intake_delegations", [])
                       if entry["session_ref"] == source), None)
    if delegation is None:
        raise ShiftError("No owner intake delegation for this native source; owner must establish its scope")
    if not request_id.strip():
        raise ShiftError("A stable source request ID is required")
    body = Intake.model_validate(payload).model_dump(mode="json")
    repository = body["repository_id"]
    mapping = config["repositories"].get(repository, {})
    branch = body["target_branch"] or mapping.get("base_branch")
    if (repository not in charter["repositories"] or repository not in delegation["repositories"]
            or body["target"] not in delegation["targets"]
            or body["publication_mode"] not in delegation["publication_modes"]
            or branch not in delegation["target_branches"]):
        raise ShiftError("Dispatch is outside the owner intake delegation's repository/target/mode/branch scope")
    current = api("/v1/captains/current")
    captain = current.get("captain")
    if not captain or captain["id"] != captain_id:
        raise ShiftError("Delegated intake requires the unique current live Captain; resolve shift current: "
                         + current.get("reason", "no reason returned"))
    owner_api("/v1/owner/status")
    key = "delegated-intake-" + hashlib.sha256(f"{source}\0{request_id}".encode()).hexdigest()
    if existing_item:
        item = owner_api(f"/v1/items/{_q(existing_item)}")
        state = item["execution"]["state"]
        if (item["repository_id"] != repository or item["goal"] != body["goal"]
                or item["acceptance_criteria"] != body["acceptance_criteria"]
                or state["target"] != body["target"]
                or state["publication_mode"] != body["publication_mode"]
                or (item["target_branch"] or mapping.get("base_branch")) != branch):
            raise ShiftError("Existing item does not match the delegated work; reconcile rather than duplicate")
    else:
        body["target_branch"] = branch
        body["context_links"].append(
            f"Delegated intake: source {source}; request {request_id}. "
            "Authority is the owner's charter delegation, not per-task original-user proof.")
        item = owner_api("/v1/items", body=body, key=key)
    # Intake retries replay the original response; report current execution, never a stale running claim.
    item = owner_api(f"/v1/items/{_q(item['id'])}")
    execution = item["execution"]
    return {"item_id": item["id"], "execution_id": execution["id"],
            "status": execution["state"]["status"], "stage": execution["state"]["stage"],
            "source_session_ref": source, "request_id": request_id,
            "authority_basis": "owner_charter_delegation", "charter_revision": charter["revision"],
            "receipt_key": None if existing_item else key, "reused_existing_item": bool(existing_item)}


def shift_bounds(captain, charter, now=None):
    age = (now or datetime.now(UTC)) - datetime.fromisoformat(captain["created_at"])
    bounds = charter["shift"]
    due = []
    if age.total_seconds() >= bounds["max_hours"] * 3600:
        due.append(f"shift age reached {bounds['max_hours']} h")
    compactions = captain.get("compaction_count")
    return {"age_minutes": int(age.total_seconds() // 60), "wakes": captain["wake_count"], **bounds,
            "compaction_count": compactions, "handoff_due": due}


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
    return {"repositories": repositories}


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
              current=None, next_wake_seconds=None):
    """Post a heartbeat with the charter's current revision. Omitted fields keep their last value.

    That includes the declared `next_wake_seconds`, which extends the server's staleness window;
    the server holds a Captain with open writers to five minutes.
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
    return {"captain": captain, "charter": charter, "shift": shift_bounds(captain, charter)}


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


def status(api, charter, captain_id=None):
    """Flags, Captains and the charter's open items: what a wake reconciles."""
    items, cursor = [], None
    while True:
        query = {"kind": "open", "limit": 100, **({"cursor": cursor} if cursor else {})}
        page = api("/v1/operator/executions?" + urlencode(query))
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    scope = set(charter["repositories"])
    scoped = [_summary(item) for item in items if item["repository_id"] in scope]
    excluded = len(items) - len(scoped)
    capacity = api("/v1/dispatch/settings")
    return {
        "issue_scout": api("/v1/issue-scout"),
        "flags": api("/v1/flags")["flags"],
        "captains": api("/v1/captains?limit=100")["captains"],
        "items": scoped,
        "excluded_items": excluded,
        "pickup_candidates": [item["item_id"] for item in sorted(
                                  scoped, key=lambda item: ("urgent", "normal", "low").index(item["priority"]))
                              if item["pickup"] and item["pickup"]["eligible"]
                              and (not captain_id or captain_id in item["pickup"]["captain_ids"])],
        "active_writers": capacity["active_writers"],
        "max_writers": capacity["max_writers"],
        "building_writers": capacity["building_writers"],
        "max_building_writers": capacity["max_building_writers"],
        "delivering_writers": capacity["delivering_writers"],
        **({"captain": api(f"/v1/captains/{_q(captain_id)}")} if captain_id else {}),
    }


def credential_path(worktree):
    result = run_git(worktree, "rev-parse", "--git-path", CREDENTIAL, check=False, error=ShiftError)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ShiftError(f"Cannot locate the writer credential in {worktree}: {detail}")
    return Path(worktree) / result.stdout.decode("utf-8", errors="surrogateescape").strip()


def _read_credential(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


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
    return template.substitute(
        item_id=item["id"], execution_id=item["execution"]["id"], repository=item["repository_id"],
        target=item["execution"]["state"]["target"], goal=item["goal"], worktree=worktree, nonce=nonce, work=work_command,
        base=base, branch=item_branch(item["id"]), publication=publication, publication_mode=mode,
        pr_footer_url=pr_footer_url,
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
            raise ShiftError("This Captain's scope or repository readiness excludes pickup")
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

    saved = next((data for data in map(_read_credential, (pending, path)) if matches(data)), None)
    route = f"/v1/items/{_q(item_id)}/executions/{_q(intent['execution_id'])}/writer"
    version = item["execution"]["version"]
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
    return text


def _since(timestamp, now):
    return (now - datetime.fromisoformat(timestamp)).total_seconds()


def next_wake(api, charter, captain, now=None):
    """Recommend the next self-wake: back off while idle, return to five minutes on any work signal.

    Work signals are writers in flight, pickup candidates for this Captain, and owner questions or
    flags that appeared since its previous heartbeat. Reinforcement and rotation are never passed.
    """
    now = now or datetime.now(UTC)
    first = WAKE_STEPS_SECONDS[0]
    elapsed = _since(captain["heartbeat_at"], now)
    scope = set(charter["repositories"])
    items, cursor = [], None
    while True:
        page = api("/v1/operator/executions?" + urlencode(
            {"kind": "open", "limit": 100, **({"cursor": cursor} if cursor else {})}))
        items.extend(item for item in page["items"] if item["repository_id"] in scope)
        cursor = page["next_cursor"]
        if not cursor:
            break
    signals = []
    if captain["state"] != "active":
        signals.append(f"Captain is {captain['state']}")
    if any(item["writer"] and item["writer"]["state"] != "ended" for item in items):
        signals.append("writers in flight")
    if any(item["pickup"] and item["pickup"]["eligible"] and captain["id"] in item["pickup"]["captain_ids"]
           for item in items):
        signals.append("pickup candidates")
    if any(item["status"] == "waiting_for_input" and item["wait_age_seconds"] is not None
           and item["wait_age_seconds"] < elapsed for item in items):
        signals.append("new owner questions")
    if any(_since(flag["first_seen"], now) < elapsed for flag in api("/v1/flags")["flags"]):
        signals.append("new flags")
    if signals:
        step = first
    else:
        previous = captain.get("next_wake_seconds") or first
        step = next((value for value in WAKE_STEPS_SECONDS if value > previous), WAKE_STEPS_SECONDS[-1])
    age = _since(captain["created_at"], now)
    timed = [REINFORCEMENT_SECONDS - age % REINFORCEMENT_SECONDS,
             charter["shift"]["max_hours"] * 3600 - age]
    seconds = min([step, *(due for due in timed if due > 0)])
    seconds = max(60, int(seconds) // 60 * 60)
    # The declared step keeps the ladder's position across bounded wakes and only widens
    # liveness up to the step, never past the two-hour cap.
    return {"seconds": seconds, "minutes": seconds // 60, "step_seconds": step, "idle": not signals,
            "reason": ", ".join(signals) or "no work signal since the previous heartbeat"}


def wake(api, charter, captain_id, *, config):
    from .issue_scout_client import scout

    workflow = prompt("captain")
    instructions = prompt("wake")
    current = api(f"/v1/captains/{_q(captain_id)}")
    upcoming = next_wake(api, charter, current)
    result = heartbeat(api, charter, captain_id, wake=True, config=config, current=current,
                       next_wake_seconds=upcoming["step_seconds"])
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
    result["issue_scout"] = scout(api, captain_id)
    return result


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
    show = actions.add_parser("prompt", parents=[shared],
                              help="print Captain, keeper, worker, intake, forwarding or resource hygiene instructions")
    show.add_argument("name", choices=["captain", "keeper", "worker", "intake", "forwarding", "hygiene"])
    actions.add_parser("charter", parents=[shared], help="validate the charter and show its revision")
    wake_up = actions.add_parser("wake", parents=[shared],
                                 help="heartbeat and print a briefing, with canonical reinforcement when due")
    wake_up.add_argument("--captain", required=True)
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
    start_writer.add_argument("--item", required=True)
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
    usage = actions.add_parser("usage", parents=[shared],
                               help="observe a bound writer's usage, including after delivery")
    for option in ("--captain", "--item", "--execution", "--writer"):
        usage.add_argument(option, required=True)
    usage.add_argument("--file", type=Path, required=True, help="allowlisted cumulative snapshot JSON")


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
    if args.shift_command == "prompt":
        print(prompt(args.name))
        return
    home = None
    if args.config is None or args.home is not None:
        from .muster import direct_config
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
            "wake": lambda: wake(api, charter, args.captain, config=config),
            "ack-reinforcement": lambda: api(f"/v1/captains/{_q(args.captain)}/reinforcement",
                                            method="PUT", body={"interval": args.interval}),
            "start": lambda: start(api, charter, args.session_ref, args.parent, runtime=config["runtime"], config=config),
            "heartbeat": lambda: _heartbeat_command(api, config, charter, args),
            "status": lambda: {**status(api, charter, args.captain),
                               "dashboard_url": config["base_url"].rstrip("/") + "/operator/"},
            "current": lambda: api("/v1/captains/current"),
            "action": lambda: api(f"/v1/items/{_q(args.item)}/captain-actions", body={
                "captain_id": args.captain, "action": args.action, "reason": args.reason}),
            "handoff": lambda: handoff(api, charter, args.captain, args.note,
                config.get("shift_command") or f"python -m phalanx shift --config {Path(args.config).resolve()}"),
            "retire-reconciler": lambda: api(f"/v1/reconcilers/{_q(args.runner_id)}", method="DELETE"),
            "archive-check": lambda: archive_check(api, config, charter, args.session, args.by,
                item_id=args.item, worktree=args.worktree, no_worktree=args.no_worktree),
            "archive-result": lambda: archive_result(api, args.session, args.outcome, args.reason, args.by),
            "launch": lambda: launch(api, config, charter, args.captain, args.item, replaces=args.replaces,
                independent_final_head_review=args.independent_final_head_review, charter_revision=args.charter_revision),
            "usage": lambda: _usage_command(api, args),
            "writer": lambda: _writer_command(api, args),
            "withdraw": lambda: api(_writer_route(args, "/withdraw"), body={
                "captain_id": args.captain, "writer_id": args.writer, "reason": args.reason, "stopped": args.stopped}),
        }
        result = handlers[args.shift_command]()
    print_json(result)
