"""Project unresolved operator flags into Captain wake actions."""

import hashlib
import json
import re

from .api_client import quote_segment
from .flaky import FLAG_PREFIX, quarantine_flags

OWNER_ACTION = "owner_action"
STARTUP_PROMPT = "writer_startup_prompt"
_REMEDY = re.compile(r"\bflag-remedy:[0-9a-f]{24}\b")
_CREATOR_REFUSAL = re.compile(
    r"only (?:the (?:native )?creator (?:can|may) archive|archive sessions (?:you|it) (?:created|currently coordinate))"
    r"|(?:cannot|can't) archive (?:a |this )?session (?:you|it) (?:did not|didn't) create"
    r"|(?:created by (?:another session|a predecessor)|not (?:its|the) creator)"
    r"|\Acreator only\Z",
    re.IGNORECASE,
)
_POLICY = (" Resolve it in this wake from fresh status: fix it, link an open remedy item whose goal names"
           " `remedy_reference`, or clear it with recorded evidence. Reuse an open item only after verifying"
           " its scope; a closed item or unrelated PR isn't a remedy. If authority or access blocks the fix,"
           " link the authorized owner's follow-up instead of assuming permission or dismissing the signal."
           " Keep producer-managed flags until their producer verifies recovery.")


def _reference(flag):
    kind = flag["kind"]
    if kind.startswith(FLAG_PREFIX):
        return kind
    if session := flag.get("session_id"):
        identity = [flag["source"], kind, session]
    else:
        identity = [flag.get(key) for key in ("source", "kind", "item_id", "execution_id", "captain_id")]
        if flag["source"] == "server" and not any(identity[2:]):
            identity.append(flag["reason"])
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
    return f"flag-remedy:{digest}"


def review_flag(api, item_id, execution_id, kind, outcome, captain_id=None):
    """Record what a Captain or the owner concluded about a past merge, which closes its flag."""
    body = {"kind": kind, "outcome": outcome, "captain_id": captain_id}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24]
    return api(f"/v1/items/{quote_segment(item_id)}/executions/{quote_segment(execution_id)}/flag-review",
               body=body, key=f"flag-review-{execution_id}-{digest}")


def escalate(api, captain_id, item_id, execution_id, *, reason=None, action=None, clear=False):
    """Put one problem a Captain can't settle in the owner's Needs you list, or remove it once settled."""
    if clear == bool(reason and reason.strip() and action and action.strip()) or (clear and (reason or action)):
        raise ValueError("Use --clear alone or provide --reason and --action")
    key = {"kind": OWNER_ACTION, "item_id": item_id, "execution_id": execution_id, "captain_id": captain_id}
    if clear:
        return api("/v1/flags/clear", body=key)
    return api("/v1/flags", method="PUT", body={**key, "reason": reason, "recovery": action, "notify_owner": True})


def owner_cleanup_flag(flag):
    session = flag.get("session_id")
    if flag["source"] != "server" or flag["kind"] != "orphan_session" or not session:
        return False
    prefix = f"Session {session} archive refused: "
    return flag["reason"].startswith(prefix) and bool(_CREATOR_REFUSAL.search(flag["reason"][len(prefix):]))


def required_flag_actions(flags, items, captain_id):
    linked = {
        reference
        for item in items
        for reference in (*quarantine_flags(item), *_REMEDY.findall(item.get("goal") or ""))
    }
    actions = []
    for flag in flags:
        reference = _reference(flag)
        if reference in linked or owner_cleanup_flag(flag):
            continue
        kind = flag["kind"]
        if kind in {"host_merge_authorization", "successor_blocked", STARTUP_PROMPT}:
            continue  # Only the owner can act, and Needs you already asks once.
        if kind.startswith(FLAG_PREFIX):
            instruction = "Run `phx shift prompt flaky-tests`; file or verify one open quarantine item via `phx shift prompt intake`."
        elif kind.startswith("checks_refresh_failed_"):
            if "phx provision-playwright --help" in flag.get("recovery", ""):
                instruction = ("Follow `docs/npm-provisioning.md` on the affected runner. Have the authorized operator run "
                               "`phx provision-playwright --environment <prepared environment> --descriptor <browsers.json> "
                               "--cache <trusted source cache>` or adopt the existing fix. Verify refresh, or link "
                               "an intake item naming the runner and owner via `phx shift prompt intake`.")
            else:
                instruction = ("Follow `docs/npm-provisioning.md#prepared-checks-refresh`; repair the named base, "
                               "environment or cursor on the affected runner, or use `phx shift prompt intake` "
                               "to assign the repair or runtime adoption to an authorized owner.")
        elif kind in {"orphan_session", "duplicate_writer"}:
            instruction = "Run `phx shift prompt cleanup`; verify native state and follow Creator-owned cleanup."
            if flag.get("session_id"):
                instruction += (" Start with `phx shift archive-status --session <flag.session_id> --by <your native session ID>`; "
                                "record cleanup or verified predecessor retention with `phx shift archive-result`.")
        elif kind == OWNER_ACTION:
            instruction = ("Escalated to the owner. Check whether they have acted; once it is settled, run "
                           "`phx shift escalate` with the same subject and `--clear`.")
        elif kind in {"deployment_failed", "deployment_missing"}:
            instruction = ("Inspect the named check on the named merge commit. Rerun it only for an infrastructure "
                           "failure; otherwise admit a fix or revert now via `phx shift prompt intake`.")
        else:
            instruction = (f"Run `phx shift status --as-captain {captain_id}` and follow "
                           "`phx shift prompt captain` (Every wake); verify the signal and act on its recovery, "
                           "or use `phx shift prompt intake` to assign the remedy.")
        actions.append({"flag": flag, "remedy_reference": reference, "instruction": instruction + _POLICY})
    return actions
