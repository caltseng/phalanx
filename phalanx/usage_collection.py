"""Collect attributable usage for a bound native writer."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
import json
from pathlib import Path

from .api_client import quote_segment
from .codex_rpc import codex_read
from .quota import CODEX_PROVIDER, COPILOT_PROVIDER, _count


CODEX_COUNTERS = {
    "input": "inputTokens", "output": "outputTokens", "cache_read": "cachedInputTokens", "total": "totalTokens",
}
COPILOT_COUNTERS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens", "reasoning": "reasoning_tokens",
}
_MAX_COUNT = 2**53 - 1


@dataclass(frozen=True)
class UsageSource:
    provider: str
    origin: str
    name: str
    snapshot: Callable
    requires_file: bool = False
    lifetime_totals: bool = False


def _source(runtime):
    source = SOURCES.get(runtime)
    if source is None:
        raise ValueError(f"No native usage source for runtime {runtime!r}; submit --file with a verified snapshot")
    return source


def add_usage_arguments(parser, *, allow_unavailable=False):
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--file", type=Path, help="allowlisted cumulative snapshot JSON")
    options.add_argument("--native", nargs="?", const="", metavar="ROW.json",
                         help="collect from the bound runtime, with a native usage row if required")
    if allow_unavailable:
        options.add_argument("--unavailable", metavar="REASON",
                             help="record why final usage could not be acquired")


def read_snapshot(path):
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict):
        raise ValueError("The usage file must hold a JSON object")
    return snapshot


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
        version = version or "app-server"
    except (OSError, LookupError) as error:
        raise ValueError("Codex app-server could not read usage for the bound thread; retry on the next wake") from error
    thread = metadata.get("thread") if isinstance(metadata, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != session:
        return {}, None, version, "Codex did not return the confirmed thread"
    created = _count(thread.get("createdAt"), _MAX_COUNT)
    # Codex creation times have whole-second precision.
    if created is None or not int(started.timestamp()) <= created <= int(cutoff.timestamp()):
        return {}, None, version, "Codex thread creation was outside writer ownership"
    updated = _count(thread.get("updatedAt"), _MAX_COUNT)
    status = thread.get("status")
    turns = history.get("data") if isinstance(history, dict) else None
    last = turns[0] if isinstance(turns, list) and len(turns) == 1 and isinstance(turns[0], dict) else {}
    completed = _count(last.get("completedAt"), _MAX_COUNT)
    if (updated is None or completed is None or not created <= completed <= updated or
            updated + 1 > cutoff.timestamp() or last.get("status") != "completed" or
            not isinstance(status, dict) or status.get("type") not in ("idle", "notLoaded")):
        return {}, None, version, "Codex thread activity could not be bounded to ended writer ownership"
    usage = result.get("threadUsage") if isinstance(result, dict) else None
    if not isinstance(usage, dict) or usage.get("threadId") != session:
        return {}, None, version, "Codex did not expose usage for the confirmed thread"
    groups = usage.get("groups")
    tokens = {}
    if isinstance(groups, list) and groups and all(isinstance(group, dict) for group in groups):
        for field, key in CODEX_COUNTERS.items():
            counters = [_count(group.get(key), _MAX_COUNT) for group in groups]
            if all(counter is not None for counter in counters):
                tokens[field] = _count(sum(counters), _MAX_COUNT)
    credits = _quantity(usage.get("estimatedUsageCreditsMicros"), 6, "Codex credits", "estimated",
                        "account/usage/read estimatedUsageCreditsMicros")
    return tokens, credits, version, "Codex thread usage with provider credit estimates when available"


def _snapshot_status(tokens, credits, *, pending=False):
    measured = credits is not None or any(value is not None for value in tokens.values())
    if not measured:
        return "unavailable"
    if pending:
        return "pending_final"
    covered = credits is not None or (tokens.get("input") is not None and tokens.get("output") is not None)
    return "observed" if covered else "partial"


def _snapshot(binding, runtime, tokens, credits, version, reason, cutoff, *,
              observed_at, account=None, series=None, pending=False):
    source = _source(runtime)
    series = series or {}
    return {
        "runtime": runtime, "provider": source.provider, "origin": source.origin, "source": source.name,
        "source_version": version,
        "account": series.get("account", account or "local"), "session_id": binding["session_id"],
        "epoch": series.get("epoch", "session-created"), "model": series.get("model"),
        "sequence": series.get("sequence", 0) + 1,
        "window_start": series.get("window_start", binding["created_at"]),
        "cutoff": cutoff, "observed_at": observed_at,
        "scope": series.get("scope", "item_exclusive"),
        "status": _snapshot_status(tokens, credits, pending=pending), "reason": reason, "tokens": tokens,
        "credits": credits, "money": None,
    }


def _copilot(session, started, window_start, cutoff, native_file):
    row = json.loads(Path(native_file).read_text(encoding="utf-8-sig"))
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
    events = _count(row.get("events"), _MAX_COUNT)
    if not events:
        return {}, None, version, "No numeric Copilot usage events within writer ownership", cutoff_text, {}
    if not max(created, window_start) <= _timestamp(row.get("last_event_at")) <= observed_cutoff:
        raise ValueError("Copilot aggregate includes an event outside the collection window")
    tokens = {field: _count(row.get(key), _MAX_COUNT) for field, key in COPILOT_COUNTERS.items()}
    coverage = {}
    if any(f"{key}_events" in row for key in COPILOT_COUNTERS.values()):
        for field, key in COPILOT_COUNTERS.items():
            measured = _count(row.get(f"{key}_events"), events)
            total = tokens[field]
            if measured is None or (measured > 0) != (total is not None):
                raise ValueError(f"Copilot query returned inconsistent coverage for {key}")
            entry = coverage[field] = {"events": events, "measured": measured}
            if measured < events:
                tokens[field] = None
                if measured:
                    entry["subtotal"] = total
    credits = None
    if _count(row.get("credit_events"), _MAX_COUNT) == events:
        credits = _quantity(row.get("total_nano_aiu"), 9, "GitHub AI credits", "provider_reported",
                            "Copilot assistant_usage_events.total_nano_aiu")
    return (tokens, credits, version, "Copilot native usage events within writer ownership", cutoff_text,
            {"token_coverage": coverage} if coverage else {})


def _claude_code(session_id, started, window_start, ended, _native_file):
    from . import claude_code

    cutoff = _timestamp(ended) if ended else datetime.now(UTC)
    cutoff_text = ended or cutoff.isoformat()
    paths = list(claude_code.config_dir().glob(f"projects/*/{session_id}.jsonl"))
    if len(paths) != 1:
        return {}, None, "transcript", "No unique Claude Code transcript for the confirmed session", cutoff_text, {}
    session = claude_code.read_session(paths[0])
    versions = [record["version"] for record in session["records"] if isinstance(record.get("version"), str)]
    version = f"claude-code {versions[-1]}" if versions else "transcript"
    created = session["created_at"] and _timestamp(session["created_at"])
    if not created or not started.replace(microsecond=started.microsecond // 1000 * 1000) <= created <= cutoff:
        return {}, None, version, "Claude Code session creation was outside writer ownership", cutoff_text, {}
    usage = claude_code.usage(session, max(created, window_start), cutoff)
    if not usage["messages"]:
        return {}, None, version, "No Claude Code usage within writer ownership", cutoff_text, {}
    subagents = usage["subagents"]
    reason = (f"Claude Code transcript usage within writer ownership, including {subagents['included']} "
              "subagent transcript(s)")
    if subagents["missing"]:
        reason += f"; partial because {subagents['missing']} subagent transcript(s) are missing or unreadable"
    return (usage["tokens"], None, version, reason, cutoff_text,
            {"model_usage": usage["model_usage"], "subagents": subagents})


def _window_snapshot(binding, previous, *, read, config, native_file, unavailable):
    """Writers submit provisional snapshots; the Captain finalizes through the writer's ended_at."""
    runtime = binding["runtime"]
    ended = binding.get("ended_at")
    if ended and binding["status"] == "observed":
        return None
    started = _timestamp(binding["created_at"])
    account = config.get("account")
    source = _source(runtime)
    series = previous or {
        "provider": source.provider, "origin": source.origin, "source": source.name, "account": account or "local",
        "epoch": "session-created", "model": None, "scope": "item_exclusive",
        "window_start": binding["created_at"],
    }
    details = {}
    if unavailable is not None:
        tokens, credits, version, reason, cutoff = {}, None, series.get("source_version", "unavailable"), unavailable, ended
        observed_at = datetime.now(UTC).isoformat()
        if previous is not None and _timestamp(previous["observed_at"]) > _timestamp(observed_at):
            observed_at = previous["observed_at"]
    else:
        native_series = (series["provider"], series["origin"], series["source"], series["epoch"], series["scope"])
        if (native_series != (source.provider, source.origin, source.name, "session-created", "item_exclusive")
                or ended and series["account"] not in ("local", account)):
            raise ValueError("This writer has a different usage source, account or scope; submit --file or --unavailable")
        tokens, credits, version, reason, cutoff, details = read(
            binding["session_id"], started, _timestamp(series["window_start"]), ended, native_file)
        observed_at = cutoff
        # Older clients may have recorded an observation later than the query cutoff.
        if previous is not None and _timestamp(previous["observed_at"]) > _timestamp(cutoff):
            observed_at = previous["observed_at"]
    snapshot = _snapshot(binding, runtime, tokens, credits, version, reason, cutoff, account=account,
                         observed_at=observed_at, series=series, pending=not ended)
    if unavailable is not None:
        snapshot.update({key: series[key] for key in ("provider", "source", "origin")})
    if snapshot["status"] != "unavailable":
        snapshot.update(details)
        if details.get("subagents", {}).get("missing"):
            snapshot["status"] = "partial"
    return snapshot


def _codex_snapshot(binding, previous, *, config, native_file, unavailable):
    runtime = binding["runtime"]
    started = _timestamp(binding.get("created_at"))
    cutoff = _timestamp(binding.get("ended_at"))
    account = config.get("account") or "local"
    source = _source(runtime)
    if previous is not None:
        if binding["status"] == "observed" and previous.get("cutoff") and _timestamp(previous["cutoff"]) == cutoff:
            return None
        if unavailable is None and (previous["source"], previous["origin"], previous["account"], previous["scope"]) != (
                source.name, source.origin, account, "item_exclusive"):
            raise ValueError("This writer already has a different usage series; submit --unavailable")
    if unavailable is not None:
        tokens, credits, version, reason = {}, None, (previous or {}).get("source_version", "unavailable"), unavailable
    else:
        tokens, credits, version, reason = _codex(binding["session_id"], started, cutoff,
                                                  command=config.get("codex_app_server"))
    snapshot = _snapshot(binding, runtime, tokens, credits, version, reason, binding["ended_at"],
                         observed_at=datetime.now(UTC).isoformat(), account=account, series=previous)
    # A final unavailable observation keeps the series' original attribution.
    if unavailable is not None and previous is not None:
        snapshot.update({key: previous[key] for key in ("provider", "origin", "source") if key in previous})
    return snapshot


SOURCES = {
    "codex": UsageSource(CODEX_PROVIDER, "app-server", "account/usage/read", _codex_snapshot, lifetime_totals=True),
    "copilot-app": UsageSource(COPILOT_PROVIDER, "app-local-history", "app_session_metadata",
                               partial(_window_snapshot, read=_copilot), requires_file=True),
    "claude-code": UsageSource("anthropic", "local-transcript", "claude_code_session_jsonl",
                               partial(_window_snapshot, read=_claude_code)),
}


def _collect(source, binding, previous, *, config, native_file, unavailable=None):
    runtime = binding["runtime"]
    if unavailable is None and bool(native_file) != source.requires_file:
        if source.requires_file:
            raise ValueError(f"Native usage for runtime {runtime!r} requires --native ROW.json")
        raise ValueError(f"Native usage for runtime {runtime!r} does not take a usage row")
    return source.snapshot(binding, previous, config=config, native_file=native_file, unavailable=unavailable)


def active_snapshot(api, *, native_file=None):
    current = api("/v1/writer")
    writer = current["writer"]
    runtime = writer["runtime"]
    source = _source(runtime)
    if source.lifetime_totals:
        raise ValueError(f"Native usage for runtime {runtime!r} can only be collected after the writer ends")
    if not writer["session_id"] or writer["ended_at"]:
        raise ValueError(f"This usage source needs an active confirmed {runtime} writer")
    usage = current.get("usage") or {}
    previous = usage.get("acquisition_error") or usage.get("snapshot")
    return _collect(source, writer, previous, config={}, native_file=native_file)


def finished_snapshot(api, *, item, execution, writer, config, native_file=None, unavailable=None,
                      reconcile_unavailable=False):
    """Bind an acquisition to a completed writer before reading native usage."""
    runtime = config["runtime"]
    source = _source(runtime)
    detail = api(f"/v1/operator/executions/{quote_segment(execution)}/timeline?limit=1")
    summary = detail["item"]
    sessions = [row for row in detail["usage"]["sessions"] if row["execution_id"] == execution]
    binding = next((row for row in sessions if row["writer_id"] == writer), None)
    if (summary["item_id"] != item or summary["status"] not in ("completed", "failed", "cancelled") or binding is None
            or (source.lifetime_totals and len(sessions) != 1 and unavailable is None)):
        raise ValueError("Native usage collection needs a matching writer on the specified closed execution "
                         "(only one writer for lifetime totals)")
    if binding["runtime"] != runtime:
        raise ValueError(f"Writer runtime {binding['runtime']!r} does not match the Captain's runtime {runtime!r}")
    if (not binding.get("session_id") or not binding.get("ended_at")
            or (unavailable is None and not binding.get("unique_binding"))):
        raise ValueError(f"Native usage collection needs a unique session bound to this Captain's runtime {runtime!r}")
    previous = binding.get("acquisition_error") or binding.get("snapshot")
    if reconcile_unavailable:
        if runtime != "copilot-app":
            raise ValueError("Unavailable usage reconciliation requires a Copilot native aggregate")
        if binding.get("reconciliation"):
            return None
        failure = binding.get("acquisition_error")
        if not failure or _timestamp(failure["cutoff"]) != _timestamp(binding["ended_at"]):
            raise ValueError("No final unavailable usage record at the writer's ended_at to reconcile")
    return _collect(source, binding, previous, config=config, native_file=native_file, unavailable=unavailable)
