"""Collect the first attributable usage observation for a completed native writer."""

from datetime import UTC, datetime
from decimal import Decimal
import json

from .api_client import quote_segment
from .codex_rpc import codex_read


SOURCES = {
    "codex": ("openai-codex", "app-server", "account/usage/read"),
    "copilot-app": ("github-copilot", "app-local-history", "app_session_metadata"),
}
CODEX_COUNTERS = {
    "input": "inputTokens", "output": "outputTokens", "cache_read": "cachedInputTokens", "total": "totalTokens",
}
COPILOT_COUNTERS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens", "reasoning": "reasoning_tokens",
}


def _count(value, maximum=2**53 - 1):
    return value if type(value) is int and 0 <= value <= maximum else None


def _quantity(value, exponent, unit, basis, source):
    count = _count(value, 2**63 - 1)
    if count is None:
        return None
    return {"amount": format(Decimal(count).scaleb(-exponent).normalize(), "f"), "unit": unit,
            "basis": basis, "source": source}


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("The completed session has no usable timestamp")
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("The completed session timestamp must specify its timezone")
    return timestamp


def _codex(session, started, cutoff, *, command):
    params = {"threadId": session}
    try:
        (result, metadata, history), version = codex_read([
            ("account/usage/read", params), ("thread/read", params),
            ("thread/turns/list", {**params, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"}),
        ], command=command)
    except (OSError, TimeoutError, LookupError):
        return {}, None, "app-server", "Codex app-server could not read usage for the bound thread"
    thread = metadata.get("thread") if isinstance(metadata, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != session:
        return {}, None, version or "app-server", "Codex did not return the confirmed thread"
    created = _count(thread.get("createdAt"))
    # Codex creation times have whole-second precision.
    if created is None or not int(started.timestamp()) <= created <= int(cutoff.timestamp()):
        return {}, None, version or "app-server", "Codex thread creation was outside writer ownership"
    updated = _count(thread.get("updatedAt"))
    status = thread.get("status")
    turns = history.get("data") if isinstance(history, dict) else None
    last = turns[0] if isinstance(turns, list) and len(turns) == 1 and isinstance(turns[0], dict) else {}
    completed = _count(last.get("completedAt"))
    if (updated is None or completed is None or not created <= completed <= updated or
            updated + 1 > cutoff.timestamp() or last.get("status") != "completed" or
            not isinstance(status, dict) or status.get("type") not in ("idle", "notLoaded")):
        return {}, None, version or "app-server", "Codex thread activity could not be bounded to ended writer ownership"
    usage = result.get("threadUsage") if isinstance(result, dict) else None
    if not isinstance(usage, dict) or usage.get("threadId") != session:
        return {}, None, version or "app-server", "Codex did not expose usage for the confirmed thread"
    groups = usage.get("groups")
    tokens = {}
    if isinstance(groups, list) and groups and all(isinstance(group, dict) for group in groups):
        for field, key in CODEX_COUNTERS.items():
            counters = [_count(group.get(key)) for group in groups]
            if all(counter is not None for counter in counters):
                tokens[field] = _count(sum(counters))
    credits = _quantity(usage.get("estimatedUsageCreditsMicros"), 6, "Codex credits", "estimated",
                        "account/usage/read estimatedUsageCreditsMicros")
    return tokens, credits, version or "app-server", "Codex thread usage with provider credit estimates when available"


def _copilot(path, session, started, window_start, cutoff=None):
    row = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(row, dict) or row.get("session_id") != session:
        raise ValueError("Copilot usage must contain the confirmed session ID in a single aggregate row")
    version = row.get("source_version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Copilot usage requires its source_version")
    cutoff_text = row.get("cutoff")
    observed_cutoff = _timestamp(cutoff_text)
    if cutoff is not None and observed_cutoff != _timestamp(cutoff):
        raise ValueError("Copilot query cutoff must match the writer's ended_at")
    created = _timestamp(row.get("session_created_at"))
    if not started.replace(microsecond=started.microsecond // 1000 * 1000) <= created <= observed_cutoff:
        raise ValueError("Copilot session creation was outside writer ownership")
    if (row.get("window_start") is not None and _timestamp(row["window_start"]) != window_start
            or row.get("window_start") is None and window_start != started):
        raise ValueError("Copilot query window_start must match the usage series")
    events = _count(row.get("events"))
    if not events:
        return {}, None, version, "No numeric Copilot usage events within writer ownership", cutoff_text
    if not max(created, window_start) <= _timestamp(row.get("last_event_at")) <= observed_cutoff:
        raise ValueError("Copilot aggregate includes an event outside the collection window")
    tokens = {field: _count(row.get(key)) for field, key in COPILOT_COUNTERS.items()}
    credits = None
    if _count(row.get("credit_events")) == events:
        credits = _quantity(row.get("total_nano_aiu"), 9, "GitHub AI credits", "provider_reported",
                            "Copilot assistant_usage_events.total_nano_aiu")
    return tokens, credits, version, "Copilot native usage events within writer ownership", cutoff_text


def copilot_snapshot(binding, previous, *, copilot_file=None, unavailable=None, account=None):
    provider, origin, source = SOURCES["copilot-app"]
    started = _timestamp(binding["created_at"])
    ended = binding.get("ended_at")
    series = previous or {
        "provider": provider, "origin": origin, "source": source, "account": account or "local",
        "epoch": "session-created", "model": None, "scope": "item_exclusive",
        "window_start": binding["created_at"],
    }
    if unavailable is not None:
        tokens, credits, version, reason, cutoff = {}, None, series.get("source_version", "unavailable"), unavailable, ended
    else:
        native_series = (series["provider"], series["origin"], series["source"], series["epoch"], series["scope"])
        if (native_series != (provider, origin, source, "session-created", "item_exclusive")
                or ended and series["account"] not in ("local", account)):
            raise ValueError("This writer has a different usage source, account or scope; submit --file or --unavailable")
        tokens, credits, version, reason, cutoff = _copilot(
            copilot_file, binding["session_id"], started, _timestamp(series["window_start"]), ended)
    measured = credits is not None or any(count is not None for count in tokens.values())
    status = "unavailable" if not measured else "pending_final" if not ended else (
        "observed" if credits is not None or (tokens.get("input") is not None and tokens.get("output") is not None)
        else "partial")
    return {**{key: series[key] for key in ("provider", "origin", "source", "account", "epoch", "model",
                                          "scope", "window_start")},
            "runtime": "copilot-app", "session_id": binding["session_id"], "source_version": version,
            "sequence": series.get("sequence", 0) + 1, "cutoff": cutoff, "observed_at": datetime.now(UTC).isoformat(),
            "status": status, "reason": reason, "tokens": tokens, "credits": credits, "money": None}


def active_copilot_snapshot(api, copilot_file):
    current = api("/v1/writer")
    writer = current["writer"]
    if writer["runtime"] != "copilot-app" or not writer["session_id"] or writer["ended_at"]:
        raise ValueError("Copilot usage needs an active confirmed Copilot App writer")
    usage = current.get("usage") or {}
    return copilot_snapshot(writer, usage.get("acquisition_error") or usage.get("snapshot"), copilot_file=copilot_file)


def finished_snapshot(api, *, item, execution, writer, runtime, account, copilot_file=None, unavailable=None,
                      codex_command=None):
    """Bind an acquisition to a completed writer before reading native usage."""
    detail = api(f"/v1/operator/executions/{quote_segment(execution)}/timeline?limit=1")
    summary = detail["item"]
    sessions = [row for row in detail["usage"]["sessions"] if row["execution_id"] == execution]
    binding = next((row for row in sessions if row["writer_id"] == writer), None)
    if (summary["item_id"] != item or summary["status"] != "completed" or binding is None
            or (runtime == "codex" and len(sessions) != 1)):
        raise ValueError("Native usage collection needs one writer on the specified completed execution")
    session = binding.get("session_id")
    if (binding["runtime"] != runtime or not session or not binding.get("ended_at")
            or (unavailable is None and not binding.get("unique_binding"))):
        raise ValueError("Native usage collection needs a unique session bound to this Captain's runtime")
    previous = binding.get("acquisition_error") or binding.get("snapshot")
    if runtime == "copilot-app":
        if binding["status"] == "observed":
            return None
        return copilot_snapshot(binding, previous, copilot_file=copilot_file, unavailable=unavailable, account=account)
    started = _timestamp(binding.get("created_at"))
    cutoff = _timestamp(binding.get("ended_at"))
    provider, origin, source = SOURCES[runtime]
    account = account or "local"
    if previous is not None:
        if (previous["source"], previous["origin"], previous["account"], previous["scope"]) != (
                source, origin, account, "item_exclusive"):
            raise ValueError("This writer already has a different usage series")
        if binding["status"] == "observed":
            return None
    tokens, credits, version, reason = _codex(session, started, cutoff, command=codex_command)
    covered = credits is not None or (tokens.get("input") is not None and tokens.get("output") is not None)
    status = "observed" if covered else (
        "partial" if any(count is not None for count in tokens.values()) else "unavailable"
    )
    return {"runtime": runtime, "provider": provider, "origin": origin, "source": source, "source_version": version,
            "account": account, "session_id": session, "epoch": "session-created", "model": None,
            "sequence": previous["sequence"] + 1 if previous else 1, "window_start": binding["created_at"],
            "cutoff": binding["ended_at"], "observed_at": datetime.now(UTC).isoformat(),
            "scope": "item_exclusive", "status": status, "reason": reason, "tokens": tokens,
            "credits": credits, "money": None}
