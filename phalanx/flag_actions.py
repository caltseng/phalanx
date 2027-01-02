"""Project unresolved operator flags into Captain wake actions."""

import hashlib
import json
import re

from .flaky import FLAG_PREFIX, quarantine_flags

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


def owner_cleanup_flag(flag):
    session = flag.get("session_id")
    if flag["source"] != "server" or flag["kind"] != "orphan_session" or not session or flag.get("retained"):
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
        if reference in linked or owner_cleanup_flag(flag) or flag.get("retained"):
            continue
        kind = flag["kind"]
        if kind == "host_merge_authorization":
            continue  # Only the owner can act, and Needs you already asks once.
        if kind in {"deployed", "deployment_pending"}:
            continue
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
        elif kind == "deployment_failed":
            instruction = ("Inspect the named check on the named merge commit. Rerun it only for an infrastructure "
                           "failure; otherwise admit a fix or revert now via `phx shift prompt intake`.")
        else:
            instruction = (f"Run `phx shift status --as-captain {captain_id}` and follow "
                           "`phx shift prompt captain` (Every wake); verify the signal and act on its recovery, "
                           "or use `phx shift prompt intake` to assign the remedy.")
        actions.append({"flag": flag, "remedy_reference": reference, "instruction": instruction + _POLICY})
    return actions
