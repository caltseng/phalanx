"""Enroll quarantine monitors and reconcile shared default-branch soak runs in workflow order."""

import io
import json
import re
import zipfile
from datetime import datetime

from .api_client import APIError, quote_segment

_ARTIFACT = re.compile(r"quarantine-soak-((?:ubuntu|windows|macos)-(?:latest|\d+(?:\.\d+)?)(?:-arm)?)-([1-9][0-9]{0,2})")
_SHA = re.compile(r"[0-9a-f]{40}")
_LIMIT = 1024 * 1024


def enroll(api, route, body, path, *, key=None):
    """Send `body` with the monitor JSON in `path`. The server owns monitor validation."""
    try:
        # Windows PowerShell writes UTF-8 files with a byte order mark.
        monitor = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        raise ValueError(f"{path} is not valid UTF-8 JSON: {error}") from error
    try:
        return api(route, key=key, body={**body, "quarantine_monitor": monitor})
    except APIError as error:
        if error.status != 422:
            raise
        try:
            problems = "\n".join(f"  {'.'.join(map(str, issue['loc'][1:]))}: {issue['msg']}"
                                 for issue in json.loads(error.detail)["detail"])
        except (KeyError, TypeError, ValueError):
            raise error from None
        raise ValueError(f"The server rejected the request; nothing was enrolled:\n{problems}") from error


def batch_results(github, run_id):
    results = []
    replicas = set()
    for artifact in github.quarantine_artifacts(run_id):
        match = _ARTIFACT.fullmatch(artifact["name"])
        if not match or artifact.get("expired"):
            continue
        runner, replica = match[1], int(match[2])
        python = "3.12" if runner.startswith("windows-") else "3.14"
        artifact_id = artifact["id"]
        if type(artifact_id) is not int or artifact_id < 1 or (runner, replica) in replicas:
            raise ValueError("Invalid or duplicate quarantine runner artifact")
        replicas.add((runner, replica))
        try:
            with zipfile.ZipFile(io.BytesIO(github.quarantine_archive(artifact_id))) as archive:
                entries = archive.infolist()
                if (len(entries) != 1 or entries[0].filename != "quarantine-soak.jsonl"
                        or entries[0].file_size > _LIMIT):
                    raise ValueError("Invalid quarantine runner archive")
                with archive.open(entries[0]) as stream:
                    raw = stream.read(_LIMIT + 1)
            if len(raw) > _LIMIT:
                raise ValueError("Oversized quarantine runner results")
            tests = set()
            for line in raw.splitlines():
                row = json.loads(line)
                if (not isinstance(row, dict) or row.keys() != {"test", "runner", "python", "outcome"}
                        or not isinstance(row["test"], str) or not 1 <= len(row["test"]) <= 512
                        or row["test"] in tests or row["runner"] != runner
                        or row["outcome"] not in ("pass", "fail")):
                    raise ValueError("Invalid or duplicate quarantine test result")
                tests.add(row["test"])
                if row.pop("python") != python:
                    raise ValueError("Quarantine runner Python version does not match blocking CI")
                results.append({**row, "replica": replica})
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
            raise ValueError(f"Unreadable quarantine artifact {artifact_id}") from error
    return results


def observe(call, github, execution, cache):
    monitor = execution["quarantine_soak"]
    merged = datetime.fromisoformat(monitor["merged_at"])
    repo = execution["repository_id"]
    # Use a shared day bucket so monitors with different merge times reuse the same listing.
    day = merged.date().isoformat()
    listing = (repo, "runs", day)
    if listing not in cache:
        cache[listing] = sorted(github.quarantine_runs(day), key=lambda run: run["run_number"])
    version = execution["version"]
    path = (f"/v1/items/{quote_segment(execution['item_id'])}"
            f"/executions/{quote_segment(execution['id'])}/quarantine-soak")
    wanted = {(pair["test"], pair["runner"]) for pair in monitor["tests"]}
    posted = 0
    for run in cache[listing]:
        if (run["run_number"] <= monitor["last_run_number"] or run["head_branch"] != "main"
                or run["event"] not in ("push", "schedule", "workflow_dispatch")
                or datetime.fromisoformat(run["created_at"]) < merged):
            continue
        run_id, head = run["id"], run["head_sha"]
        if type(run_id) is not int or run_id < 1 or not _SHA.fullmatch(head):
            raise ValueError("Invalid quarantine workflow run")
        key = (repo, "ancestry", monitor["fix"], head)
        if key not in cache:
            cache[key] = github.is_on_branch(monitor["fix"], head)
        if not cache[key]:
            continue
        if run["status"] != "completed":
            break
        # The workflow skips actual jobs on reruns; retained artifacts are from attempt one.
        key = (repo, "results", run_id)
        if key not in cache:
            cache[key] = batch_results(github, run_id)
        results = [r for r in cache[key] if (r["test"], r["runner"]) in wanted]
        if not results:
            continue
        updated = call(path, {"expected_version": version, "run_id": run_id,
                              "run_number": run["run_number"], "attempt": 1, "results": results})
        posted += 1
        version = updated["version"]
        if updated["state"]["status"] != "waiting_for_external":
            break
    return posted
