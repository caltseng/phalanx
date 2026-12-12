"""Provider quota observations from verified, documented sources.

Only the sources listed in docs/work-items.md#provider-quota-monitoring are read. A provider or
runtime without one reports an explicit `unavailable` observation; Phalanx never estimates
remaining quota from token counts, history or billing multipliers.
"""

from datetime import UTC, datetime
import json
import math
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import threading
import time


def _quota_sources():
    package = Path(__file__).resolve().parent
    try:
        return json.loads((package / "_quota_sources" / "verified.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        # Source checkouts use the same file that Go embeds and the wheel packages.
        path = package.parent / "server" / "internal" / "contract" / "quota_sources" / "verified.json"
        return json.loads(path.read_text(encoding="utf-8"))


_SOURCES = _quota_sources()
CODEX_PROVIDER = _SOURCES["codex"]["provider"]
CODEX_SOURCE = _SOURCES["codex"]["source"]
COPILOT_PROVIDER = _SOURCES["copilot"]["provider"]
COPILOT_SOURCE = _SOURCES["copilot"]["source"]


def now_iso():
    return datetime.now(UTC).isoformat()


def provider_for(runtime):
    if runtime.startswith("codex"):
        return CODEX_PROVIDER
    if runtime.startswith("copilot"):
        return COPILOT_PROVIDER
    return runtime


def unavailable(provider, reason, *, observed_at=None, source="none", source_version=None):
    return {"provider": provider, "source": source, "source_version": source_version,
            "observed_at": observed_at or now_iso(), "status": "unavailable", "reason": reason, "buckets": []}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _field(body, *names):
    for name in names:
        if name in body:
            return body[name]
    return None


def _epoch(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat() if _number(seconds) and seconds > 0 else None


def _date(text):
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).isoformat()


def _observed(buckets, provider, source, source_version, observed_at, empty_reason):
    if not buckets:
        return unavailable(provider, empty_reason, observed_at=observed_at, source=source,
                           source_version=source_version)
    return {"provider": provider, "source": source, "source_version": source_version,
            "observed_at": observed_at, "status": "observed", "reason": None, "buckets": buckets}


def codex_rate_limits(result, *, observed_at=None, source_version=None):
    """Normalize a Codex app-server `account/rateLimits/read` result.

    Prefers the multi-bucket `rateLimitsByLimitId` view and falls back to the single
    `rateLimits` view older app-servers return. Each primary/secondary window becomes one
    bucket; remaining is the exact complement of the reported `usedPercent`.
    """
    if not isinstance(result, dict):
        raise ValueError("Codex rate-limit result must be a JSON object")
    observed_at = observed_at or now_iso()
    by_id = result.get("rateLimitsByLimitId")
    views = list(by_id.values()) if isinstance(by_id, dict) and by_id else [result.get("rateLimits")]
    buckets = []
    for view in views:
        if not isinstance(view, dict):
            continue
        limit = view.get("limitId") if isinstance(view.get("limitId"), str) and view.get("limitId") else "codex"
        label = view.get("limitName") if isinstance(view.get("limitName"), str) and view.get("limitName") else None
        reached = view.get("rateLimitReachedType")
        for window in ("primary", "secondary"):
            values = view.get(window)
            if not isinstance(values, dict):
                continue
            used = values.get("usedPercent")
            used = used if _number(used) else None
            minutes = values.get("windowDurationMins")
            buckets.append({
                "id": f"{limit}.{window}", "label": label, "used_percent": used,
                "remaining_percent": None if used is None else 100 - used,
                "used": None, "entitlement": None, "unlimited": False,
                "window_minutes": minutes if _count(minutes) else None,
                "resets_at": _epoch(values.get("resetsAt")),
                "limit_reached": reached if isinstance(reached, str) and reached else None,
            })
    return _observed(buckets, CODEX_PROVIDER, CODEX_SOURCE, source_version, observed_at,
                     "Codex app-server returned no rate-limit windows for this account")


def copilot_account_quota(result, *, observed_at=None, source_version=None):
    """Normalize a Copilot SDK `account.getQuota` result (`quotaSnapshots` by quota type).

    `entitlementRequests` of -1 means unlimited, which has no remaining percentage.
    Accepts the RPC's camelCase or an SDK's snake_case spelling.
    """
    if not isinstance(result, dict):
        raise ValueError("Copilot quota result must be a JSON object")
    observed_at = observed_at or now_iso()
    snapshots = _field(result, "quotaSnapshots", "quota_snapshots")
    buckets = []
    for key, values in sorted(snapshots.items()) if isinstance(snapshots, dict) else ():
        if not isinstance(values, dict) or not isinstance(key, str) or not key.strip():
            continue
        entitlement = _field(values, "entitlementRequests", "entitlement_requests")
        unlimited = entitlement == -1
        remaining = _field(values, "remainingPercentage", "remaining_percentage")
        buckets.append({
            "id": key, "label": None, "used_percent": None,
            "remaining_percent": remaining if not unlimited and _number(remaining) else None,
            "used": _count(_field(values, "usedRequests", "used_requests")),
            "entitlement": None if unlimited else _count(entitlement), "unlimited": unlimited,
            "window_minutes": None, "resets_at": _date(_field(values, "resetDate", "reset_date")),
            "limit_reached": None,
        })
    return _observed(buckets, COPILOT_PROVIDER, COPILOT_SOURCE, source_version, observed_at,
                     "Copilot account.getQuota returned no quota snapshots")


def _rpc_reader(stream, queue):
    for line in stream:
        queue.put(line)
    queue.put(None)


def collect_codex(command=None, *, timeout=30):
    """Read the signed-in Codex account's rate limits through `codex app-server` (stdio JSON-RPC).

    Only initializes the app-server and calls `account/rateLimits/read`; it starts no
    thread or turn and reads no session history. `command` overrides the app-server argv.
    """
    if command is None:
        executable = shutil.which("codex")
        if not executable:
            return unavailable(CODEX_PROVIDER, "Codex CLI not found on PATH; account rate limits are unavailable",
                               source=CODEX_SOURCE)
        command = [executable, "app-server"]
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    except OSError as error:
        return unavailable(CODEX_PROVIDER, f"Cannot start codex app-server: {error.strerror or error}",
                           source=CODEX_SOURCE)
    lines = Queue()
    reader = threading.Thread(target=_rpc_reader, args=(process.stdout, lines), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout

    def call(message, expected):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        while expected is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("codex app-server did not answer in time")
            try:
                line = lines.get(timeout=remaining)
            except Empty:
                raise TimeoutError("codex app-server did not answer in time") from None
            if line is None:
                raise ConnectionError("codex app-server exited before answering")
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if isinstance(reply, dict) and reply.get("id") == expected:
                if "error" in reply:
                    error = reply["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    raise LookupError(str(message or "request failed")[:300])
                return reply.get("result")

    try:
        hello = call({"method": "initialize", "id": 0,
                      "params": {"clientInfo": {"name": "phalanx", "title": "Phalanx", "version": "1"}}}, 0)
        call({"method": "initialized"}, None)
        observed_at = now_iso()
        result = call({"method": "account/rateLimits/read", "id": 1}, 1)
    except (OSError, TimeoutError, ConnectionError, LookupError) as error:
        return unavailable(CODEX_PROVIDER, f"Codex account/rateLimits/read failed: {error}", source=CODEX_SOURCE)
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        process.kill()
        process.wait(timeout=10)
        reader.join(timeout=10)
        if not reader.is_alive():
            process.stdout.close()
    agent = hello.get("userAgent") if isinstance(hello, dict) else None
    match = re.search(r"/([0-9][^ ]*)", agent) if isinstance(agent, str) else None
    version = f"codex-cli {match.group(1)}" if match else None
    if not isinstance(result, dict):
        return unavailable(CODEX_PROVIDER, "Codex account/rateLimits/read returned no result object",
                           observed_at=observed_at, source=CODEX_SOURCE, source_version=version)
    return codex_rate_limits(result, observed_at=observed_at, source_version=version)
