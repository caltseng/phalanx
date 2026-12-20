"""Flaky-test handling: failure classification, writer signals and deduplicated suspicion flags.

Writers classify a failing required check against their diff and, when it is unrelated, hold
delivery with a structured signal in the existing external-hold reason. The reconciler folds
those signals and its own GitHub evidence into a seven-day ledger and keeps one stored
`flaky_test_suspected_<hash>` flag per repository and test id. See docs/flaky-tests.md.
"""

from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re

from .json_utils import write_json

WINDOW = timedelta(days=7)
FLAG_PREFIX = "flaky_test_suspected_"
_FLAG_REFERENCE = re.compile(FLAG_PREFIX + "[0-9a-f]{24}")
SIGNAL_MARKER = "flaky_test_signal "
LEDGER = "flaky-ledger.json"
# Evidence that makes a test suspect. A plain red check on a PR may be that PR's own regression,
# so it only supports a suspect; cancelled or superseded runs are not failures.
_SUSPECT = {"fail_then_pass", "writer_signal", "base_failure"}
_FAILED = {"failure", "startup_failure", "timed_out"}
_CHECK_PREFIX = "check:"
_MAX_EVIDENCE = 20


def flag_kind(repository, test_id):
    digest = hashlib.sha256(f"{repository}\0{test_id}".encode("utf-8")).hexdigest()[:24]
    return FLAG_PREFIX + digest


def check_test_id(check):
    """The reconciler only sees check runs, so a check name stands in for its tests."""
    return _CHECK_PREFIX + check


def classify(test_paths, changed_paths, *, imports_complete=False, recent_failures=(), rerun=None):
    """Classify a failing required check as related or unrelated to the writer's diff.

    Unrelated evidence: an attested complete set of test, fixture, helper and import paths
    (not a lone file) is outside the diff; the same test failed on the base or another PR
    within seven days; or one same-head diagnostic rerun passed. Overlap with any supplied
    path is always related.
    """
    paths = {Path(path) for path in test_paths if path}
    changed = {Path(path) for path in changed_paths if path}
    overlap = sorted(paths & changed)
    attestation = "attested" if imports_complete else "not attested"
    evidence = [f"supplied paths: {len(paths)} (complete import set: {attestation})"]
    if overlap:
        evidence.append("diff touches supplied paths: " + ", ".join(path.as_posix() for path in overlap[:10]))
        return {"classification": "related", "evidence": evidence}
    outside_diff = imports_complete and len(paths) > 1
    if outside_diff:
        evidence.append("attested test, fixtures, helpers and imports are outside the diff")
    elif imports_complete:
        evidence.append("path evidence requires more than one distinct path")
    if recent_failures:
        evidence.append("same test failed on the base or another PR within 7 days: "
                        + ", ".join(recent_failures[:10]))
    if rerun == "passed":
        evidence.append("one same-head diagnostic rerun passed")
    elif rerun == "failed":
        evidence.append("one same-head diagnostic rerun failed again")
    unrelated = outside_diff or bool(recent_failures) or rerun == "passed"
    if not unrelated:
        evidence.append("no unrelated evidence: debug it in this PR")
    return {"classification": "unrelated" if unrelated else "related", "evidence": evidence}


def signal_text(signal):
    return SIGNAL_MARKER + json.dumps(signal, sort_keys=True, separators=(",", ":"))


def parse_signal(text):
    """Return the structured signal embedded in a hold reason or progress note, or None."""
    if not isinstance(text, str) or SIGNAL_MARKER not in text:
        return None
    try:
        signal, _ = json.JSONDecoder().raw_decode(text, text.index(SIGNAL_MARKER) + len(SIGNAL_MARKER))
    except ValueError:
        return None
    if (not isinstance(signal, dict) or not isinstance(signal.get("test_id"), str) or not signal["test_id"]
            or not isinstance(signal.get("check"), str) or not isinstance(signal.get("run_urls", []), list)):
        return None
    return signal


def execution_signals(execution):
    """Writer signals in an execution's delivery hold or latest progress note."""
    texts = (execution.get("wait_reason"), (execution.get("writer") or {}).get("progress_note"))
    return [signal for text in texts if (signal := parse_signal(text)) is not None]


def quarantine_flags(execution):
    """Suspicion flags that an open quarantine item names in its goal."""
    return sorted(set(_FLAG_REFERENCE.findall(execution.get("goal") or "")))


def _when(row, now):
    stamp = row.get("completed_at") or row.get("started_at")
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC)
    except (AttributeError, ValueError):
        return now


def run_evidence(check_runs, sha, names, now):
    """Read every attempt of the named check runs on one commit.

    Yields (name, kind, url, at): `fail_then_pass` when a later attempt passed after a failed
    one, otherwise `failed` when the latest completed attempt failed.
    """
    attempts = {}
    for row in check_runs:
        if (row.get("name") in names and row.get("head_sha") == sha and row.get("status") == "completed"
                and type(row.get("id")) is int):
            attempts.setdefault(row["name"], []).append(row)
    for name, rows in sorted(attempts.items()):
        rows.sort(key=lambda row: row["id"])
        failed = [row for row in rows if row.get("conclusion") in _FAILED]
        latest = rows[-1]
        if failed and latest.get("conclusion") == "success" and failed[0]["id"] < latest["id"]:
            yield name, "fail_then_pass", failed[-1].get("html_url") or "", _when(failed[-1], now)
        elif latest.get("conclusion") in _FAILED:
            yield name, "failed", latest.get("html_url") or "", _when(latest, now)


class Ledger:
    """Seven days of flaky-test evidence, kept in the reconciler's state directory."""

    def __init__(self, path):
        self.path = Path(path)
        self.entries = []
        # Flags this reconciler raised, so it reads and clears flags only when it owns some.
        self.raised = []
        self.saved = None

    @classmethod
    def load(cls, path):
        ledger = cls(path)
        try:
            data = json.loads(ledger.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ledger
        if isinstance(data, dict):
            ledger.entries = [entry for entry in data.get("entries") or () if isinstance(entry, dict) and {
                "repository", "test_id", "kind", "source", "url", "at"} <= set(entry)]
            ledger.raised = [kind for kind in data.get("raised") or () if isinstance(kind, str)]
        ledger.saved = ledger.snapshot()
        return ledger

    def snapshot(self):
        return json.loads(json.dumps({"entries": self.entries, "raised": self.raised}))

    def save(self):
        """Write only on change; the reconciler's state directory holds it."""
        current = self.snapshot()
        if current == (self.saved or {"entries": [], "raised": []}):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, current)
        self.saved = current

    def record(self, repository, test_id, kind, source, url, at, check=None):
        """Keep the first sighting, so an unchanged suspect keeps an unchanged flag.

        Writer signals name their check, so check-level reconciler evidence can join them.
        """
        key = (repository, test_id, kind, source, url)
        if not any((entry["repository"], entry["test_id"], entry["kind"], entry["source"], entry["url"]) == key
                   for entry in self.entries):
            entry = {"repository": repository, "test_id": test_id, "kind": kind,
                     "source": source, "url": url, "at": at.astimezone(UTC).isoformat()}
            if check:
                entry["check"] = check
            self.entries.append(entry)

    def prune(self, now):
        cutoff = (now - WINDOW).isoformat()
        self.entries = [entry for entry in self.entries if entry["at"] >= cutoff]

    def suspects(self, links=()):
        """Group evidence by (repository, test id); keep only groups that are suspect.

        One flaky test keeps one flag: check-level reconciler evidence joins the writer test IDs
        signalled for that check, unless an item already links the check-level flag, in which
        case those writer signals join it instead.
        """
        named = {}
        for entry in self.entries:
            if entry["kind"] == "writer_signal" and entry.get("check"):
                named.setdefault((entry["repository"], entry["check"]), set()).add(entry["test_id"])
        groups = {}
        for entry in self.entries:
            repository, test_id = entry["repository"], entry["test_id"]
            check_level = check_test_id(entry.get("check") or "")
            if test_id.startswith(_CHECK_PREFIX):
                check = test_id[len(_CHECK_PREFIX):]
                if flag_kind(repository, test_id) not in links and named.get((repository, check)):
                    for target in sorted(named[(repository, check)]):
                        groups.setdefault((repository, target), []).append(entry)
                    continue
            elif entry.get("check") and flag_kind(repository, check_level) in links:
                test_id = check_level
            groups.setdefault((repository, test_id), []).append(entry)
        result = {}
        for key, entries in sorted(groups.items()):
            if any(entry["kind"] in _SUSPECT for entry in entries):
                result[key] = sorted(entries, key=lambda entry: entry["at"], reverse=True)
        return result


def validate_registry(data):
    """Return problems with a quarantine registry (`.github/quarantine.json`); empty means valid."""
    if not isinstance(data, dict) or not isinstance(data.get("quarantined"), list) or set(data) != {"quarantined"}:
        return ["the registry must be an object with only a `quarantined` list"]
    problems, seen = [], set()
    for index, entry in enumerate(data["quarantined"]):
        where = f"quarantined[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be an object")
            continue
        for field in ("test", "item", "date", "reenable"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                problems.append(f"{where}.{field} must be non-empty text")
        try:
            datetime.strptime(entry.get("date") or "", "%Y-%m-%d")
        except (TypeError, ValueError):
            problems.append(f"{where}.date must be YYYY-MM-DD")
        runners = entry.get("runners", [])
        if not isinstance(runners, list) or not all(isinstance(runner, str) and runner for runner in runners):
            problems.append(f"{where}.runners must be a list of runner classes")
        extra = set(entry) - {"test", "item", "date", "reenable", "runners"}
        if extra:
            problems.append(f"{where} has unknown fields: {', '.join(sorted(extra))}")
        if entry.get("test") in seen:
            problems.append(f"{where}.test is listed twice")
        seen.add(entry.get("test"))
    return problems


def flag_body(repository, test_id, entries, item=None):
    kind = flag_kind(repository, test_id)
    sources = sorted({entry["source"] for entry in entries})
    lines = [f"{entry['at']} {entry['kind']} {entry['source']} {entry['url']}".strip()
             for entry in entries[:_MAX_EVIDENCE]]
    reason = (f"{repository}: test {test_id} suspected flaky across {len(sources)} source(s) in 7 days. "
              + (f"Quarantine item: {item}. " if item else "No quarantine item yet. ")
              + "Evidence: " + "; ".join(lines))
    if item:
        recovery = (f"Informational: item {item} quarantines and investigates it; held writers resume "
                    "when it is quarantined on the base or the check passes")
    else:
        recovery = (f"Captain: file or reuse one quarantine-and-investigate item for {repository} "
                    f"whose goal names {kind}; see `phx shift prompt flaky-tests`")
    return {"kind": kind, "reason": reason[:16000], "recovery": recovery}


def sync_flags(call, ledger, links, now=None):
    """Raise or refresh one stored flag per suspect; clear the ones this reconciler raised.

    With no suspects and nothing raised before, it makes no API call.
    """
    now = now or datetime.now(UTC)
    ledger.prune(now)
    suspects = ledger.suspects(links)
    if not suspects and not ledger.raised:
        return []
    existing = {flag["kind"]: flag for flag in call("/v1/flags")["flags"]
                if flag.get("source") == "stored" and flag["kind"].startswith(FLAG_PREFIX)}
    wanted = {}
    for (repository, test_id), entries in suspects.items():
        body = flag_body(repository, test_id, entries, links.get(flag_kind(repository, test_id)))
        wanted[body["kind"]] = body
    for kind, body in wanted.items():
        current = existing.get(kind)
        if current is None or (current["reason"], current["recovery"]) != (body["reason"], body["recovery"]):
            call("/v1/flags", body, method="PUT")
    for kind in sorted(set(ledger.raised) - set(wanted)):
        if kind in existing:
            call("/v1/flags/clear", {"kind": kind})
    ledger.raised = sorted(wanted)
    return ledger.raised
