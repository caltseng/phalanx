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
_FLAG_REFERENCE = re.compile(r"\b" + FLAG_PREFIX + r"[0-9a-f]{24}\b", re.ASCII)
SIGNAL_MARKER = "flaky_test_signal "
LEDGER = "flaky-ledger.json"
# Evidence that makes a test suspect. A plain red check on a PR may be that PR's own regression,
# so it only supports a suspect; cancelled or superseded runs are not failures.
_SUSPECT = {"fail_then_pass", "writer_signal", "base_failure"}
_MAX_EVIDENCE = 20


def flag_kind(repository, test_id):
    digest = hashlib.sha256(f"{repository}\0{test_id}".encode()).hexdigest()[:24]
    return FLAG_PREFIX + digest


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


def evidence_time(stamp):
    if isinstance(stamp, str):
        try:
            at = datetime.fromisoformat(stamp)
            if at.tzinfo is not None:
                return at.astimezone(UTC)
        except ValueError:
            pass
    return None


def _when(row, now):
    at = evidence_time(row.get("completed_at"))
    return at if at is not None and at <= now else None


def run_evidence(check_runs, sha, now):
    """Read only check runs that explicitly report execution of an exact test.

    A check named `test: <id>` must attest to its assertion result in the output title.
    An aggregate conclusion, a skipped test, or an infrastructure failure is not evidence.
    """
    attempts = {}
    for row in check_runs:
        name = row.get("name") or ""
        if (not name.startswith("test: ") or not name[6:] or row.get("head_sha") != sha
                or row.get("status") != "completed" or type(row.get("id")) is not int):
            continue
        test = name[6:]
        title = (row.get("output") or {}).get("title")
        result = {"success": "passed", "failure": "failed"}.get(row.get("conclusion"))
        at = _when(row, now)
        if result and at and title == f"test {result}: {test}":
            attempts.setdefault(test, []).append((result, row, at))
    for test, results in sorted(attempts.items()):
        rows = sorted(results, key=lambda pair: pair[1]["id"])
        result, latest, at = rows[-1]
        if result == "passed":
            failed = next(((row, when) for verdict, row, when in reversed(rows[:-1]) if verdict == "failed"), None)
            if failed:
                yield test, "fail_then_pass", failed[0].get("html_url") or "", failed[1]
        yield test, result, latest.get("html_url") or "", at


class Ledger:
    """Seven days of flaky-test evidence, kept in the reconciler's state directory."""

    def __init__(self, path):
        self.path = Path(path)
        self.entries = []
        # Flags this reconciler raised, so it reads and clears flags only when it owns some.
        self.raised = []
        self.cutoffs = {}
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
            cutoffs = data.get("cutoffs")
            if isinstance(cutoffs, dict):
                ledger.cutoffs = {kind: at for kind, at in cutoffs.items() if evidence_time(at)}
        ledger.saved = ledger.snapshot()
        return ledger

    def snapshot(self):
        return json.loads(json.dumps({"entries": self.entries, "raised": self.raised, "cutoffs": self.cutoffs}))

    def save(self):
        """Write only on change; the reconciler's state directory holds it."""
        current = self.snapshot()
        if current == (self.saved or {"entries": [], "raised": [], "cutoffs": {}}):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, current)
        self.saved = current

    def record(self, repository, test_id, kind, source, url, at, *, proof=None):
        """Keep the first sighting, so an unchanged suspect keeps an unchanged flag.

        Sources identify the PR, or the base commit for a fresh named test pass.
        """
        key = (repository, test_id, kind, source, url)
        if not any((entry["repository"], entry["test_id"], entry["kind"], entry["source"], entry["url"]) == key
                   for entry in self.entries):
            entry = {"repository": repository, "test_id": test_id, "kind": kind,
                     "source": source, "url": url, "at": at.astimezone(UTC).isoformat()}
            if proof:
                entry["proof"] = proof
            self.entries.append(entry)

    def prune(self, now):
        cutoff = (now - WINDOW).isoformat()
        self.entries = [entry for entry in self.entries if entry["at"] >= cutoff]
        self.cutoffs = {kind: at for kind, at in self.cutoffs.items() if at >= cutoff}

    def suspects(self, resolutions=None):
        """Group by exact test identity; never fan out a check result to its tests."""
        resolutions = resolutions or {}
        groups = {}
        for entry in self.entries:
            repository, test_id = entry["repository"], entry["test_id"]
            if test_id.startswith("check:") or entry.get("check"):
                continue  # Legacy aggregate runs and unattested writer signals.
            groups.setdefault((repository, test_id), []).append(entry)
        result = {}
        for key, entries in sorted(groups.items()):
            flag = flag_kind(*key)
            cutoff = self.cutoffs.get(flag, "")
            resolution = resolutions.get((key[0], flag))
            if resolution:
                at, no_change = resolution
                if no_change:
                    cutoff = max(cutoff, at)
                else:
                    passes = set()
                    for entry in sorted(entries, key=lambda row: (row["at"], row["kind"] != "base_pass")):
                        if entry["at"] <= at:
                            continue
                        if entry["kind"] != "base_pass":
                            passes.clear()
                        else:
                            passes.add(entry["source"])
                            if len(passes) >= 2:
                                cutoff = max(cutoff, entry["at"])
                if cutoff:
                    self.cutoffs[flag] = cutoff
            entries = [entry for entry in entries if entry["at"] > cutoff]
            failures = [entry for entry in entries if entry["kind"] != "base_pass"]
            if any(entry["kind"] in _SUSPECT for entry in failures):
                result[key] = sorted(failures, key=lambda entry: entry["at"], reverse=True)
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
        problems.extend(f"{where}.{field} must be non-empty text" for field in ("test", "item", "date", "reenable")
                        if not isinstance(entry.get(field), str) or not entry[field].strip())
        try:
            datetime.strptime(entry.get("date") or "", "%Y-%m-%d")
        except (TypeError, ValueError):
            problems.append(f"{where}.date must be YYYY-MM-DD")
        runners = entry.get("runners", [])
        if not isinstance(runners, list) or not all(isinstance(runner, str) and runner for runner in runners):
            problems.append(f"{where}.runners must be a list of runner classes")
        if "suite" in entry and entry["suite"] != "unittest":
            problems.append(f"{where}.suite must be unittest when present")
        extra = set(entry) - {"test", "item", "date", "reenable", "runners", "suite"}
        if extra:
            problems.append(f"{where} has unknown fields: {', '.join(sorted(extra))}")
        if entry.get("test") in seen:
            problems.append(f"{where}.test is listed twice")
        seen.add(entry.get("test"))
    return problems


def flag_body(repository, test_id, entries, item=None):
    kind = flag_kind(repository, test_id)
    sources = sorted({entry["source"] for entry in entries})
    lines = [f"{entry['at']} {entry['kind']} {entry['source']} {entry['url']} {entry.get('proof', '')}".strip()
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


def sync_flags(call, ledger, links, now=None, *, resolutions=None):
    """Raise or refresh one stored flag per suspect; clear the ones this reconciler raised.

    With no suspects and nothing raised before, it makes no API call.
    """
    now = now or datetime.now(UTC)
    ledger.prune(now)
    suspects = ledger.suspects(resolutions)
    if not suspects and not ledger.raised:
        return []
    existing = {flag["kind"]: flag for flag in call("/v1/flags")["flags"]
                if flag.get("source") == "stored" and flag["kind"].startswith(FLAG_PREFIX)}
    wanted = {}
    for (repository, test_id), entries in suspects.items():
        body = flag_body(repository, test_id, entries, links.get((repository, flag_kind(repository, test_id))))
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
