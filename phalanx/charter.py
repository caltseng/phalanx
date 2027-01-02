"""Shift configuration and charter loading shared by `phx shift`, `phx muster` and deployment.

The charter is the owner's policy file; its revision is the SHA-256 of its bytes. Intake
delegations in the charter scope what a runtime-verified relay may admit on the owner's behalf.
"""

import hashlib
import json
from pathlib import Path
import tomllib

from .api_client import quote_segment as _q
from .git import run_git
from .session_links import PREFIX, captain_lookup_route, session_reference
from .tool_path import distrust_writer_directories

CHARTER_LISTS = ("repositories", "allowed_actions", "escalate", "stop_when")
# Elapsed-time rotation. Actual degradation remains an independent reason to hand off.
SHIFT_DEFAULTS = {"max_hours": 24}
WRITER_STALL_DEFAULT_SECONDS = 1800
# Optional client launcher settings, each with a working value to show when one is invalid.
LAUNCHER_EXAMPLES = {
    "codex_app_server": ["codex", "app-server"],
    "claude_code": ["claude"],
    "claude_code_terminal": ["cmd", "/c", "start", ""],
}
# How `shift claude-writer` starts writers; only `app-or-terminal` falls back to a terminal on its own.
CLAUDE_CODE_LAUNCH = ("terminal", "app", "app-or-terminal", "background")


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
    if "workspace_read_only" in config and type(config["workspace_read_only"]) is not bool:
        raise ShiftError("Shift config workspace_read_only must be a boolean")
    stall_seconds = config.get("writer_stall_seconds", WRITER_STALL_DEFAULT_SECONDS)
    if type(stall_seconds) is not int or stall_seconds < 1:
        raise ShiftError("Shift config writer_stall_seconds must be a positive integer")
    for repository, mapping in config["repositories"].items():
        if "checks_environment" in mapping:
            environment = mapping["checks_environment"]
            if not isinstance(environment, str) or not environment.strip():
                raise ShiftError(f"Repository {repository} checks_environment must be non-empty text")
    for key, example in LAUNCHER_EXAMPLES.items():
        # Only the executable must be non-empty: `start ""` needs its empty window title.
        if key in config and not (
                isinstance(config[key], list) and config[key]
                and all(isinstance(part, str) for part in config[key]) and config[key][0].strip()):
            raise ShiftError(f"Shift config {key} must be an argv list of strings that starts with an "
                             f"executable, for example {json.dumps(example)}")
    launch = config.get("claude_code_launch", "terminal")
    if launch not in CLAUDE_CODE_LAUNCH:
        raise ShiftError(f"Shift config claude_code_launch must be one of {', '.join(CLAUDE_CODE_LAUNCH)}")
    if launch == "app-or-terminal" and "claude_code_terminal" not in config:
        raise ShiftError("Shift config claude_code_launch app-or-terminal needs claude_code_terminal")
    if "codex_app_server_socket" in config:
        path = config["codex_app_server_socket"]
        if not isinstance(path, str) or not Path(path).is_absolute() or "\0" in path:
            raise ShiftError("Shift config codex_app_server_socket must be an absolute Unix socket path")
    distrust_writer_directories(config)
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
        value = charter.setdefault(key, []) if key == "repositories" else charter.get(key)
        if not (isinstance(value, list) and (value or key == "repositories")
                and all(isinstance(entry, str) and entry.strip() for entry in value)):
            required = "a list" if key == "repositories" else "a non-empty list"
            raise ShiftError(f"Charter {key} must be {required} of text")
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
                     *, existing_item=None, captain_session=None):
    """Apply owner charter scope to a runtime-verified relay, not to claimed user provenance."""
    source = session_reference(source, config["runtime"])
    delegation = next((entry for entry in charter.get("intake_delegations", [])
                       if entry["session_ref"] == source), None)
    if delegation is None:
        raise ShiftError("No owner intake delegation for this native source; owner must establish its scope")
    if not request_id.strip():
        raise ShiftError("A stable source request ID is required")
    if not isinstance(payload, dict):
        raise ShiftError("Delegated intake payload must be a JSON object")
    # Only scope fields need defaults here; the server validates and normalizes the rest.
    body = {"target": "checked_in", "publication_mode": "ready", "target_branch": None, **payload}
    if not isinstance(body.get("context_links", []), list):
        raise ShiftError("Delegated intake context_links must be a list")
    body["context_links"] = list(body.get("context_links", []))
    repository = body.get("repository_id")
    mapping = config["repositories"].get(repository, {}) if isinstance(repository, str) else {}
    branch = body["target_branch"] or mapping.get("base_branch")
    if (repository not in charter["repositories"] or repository not in delegation["repositories"]
            or body["target"] not in delegation["targets"]
            or body["publication_mode"] not in delegation["publication_modes"]
            or branch not in delegation["target_branches"]):
        raise ShiftError("Dispatch is outside the owner intake delegation's repository/target/mode/branch scope")
    if captain_session is not None:
        prefix = PREFIX.get(config["runtime"])
        if not prefix or not captain_session.startswith(prefix):
            raise ShiftError("The Captain session reference must be scoped to the configured native runtime")
    current = api(captain_lookup_route(captain_session))
    captain = current.get("captain")
    if not captain or captain["id"] != captain_id:
        raise ShiftError("Delegated intake requires the exact current live Captain; resolve shift current: "
                         + current.get("reason", "no reason returned"))
    owner_api("/v1/owner/status")
    key = "delegated-intake-" + hashlib.sha256(f"{source}\0{request_id}".encode()).hexdigest()
    if existing_item:
        item = owner_api(f"/v1/items/{_q(existing_item)}")
        state = item["execution"]["state"]
        if (item["repository_id"] != repository or item["goal"] != body.get("goal")
                or item["acceptance_criteria"] != body.get("acceptance_criteria", [])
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
