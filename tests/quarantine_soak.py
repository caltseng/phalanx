"""Run registered quarantines and emit one attributed result per completed test."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
BROWSER = "operator-board-fixture.html (1920px): Staleness does not change collapsed rows"
ROUTES = "operator-routes-fixture.html (800px)"
GO_ID = re.compile(r"(github\.com/caltseng/phalanx/server/[\w/]+)::(Test\w+)")
HOSTED = re.compile(r"(?:ubuntu|windows|macos)-(?:latest|\d+(?:\.\d+)?)(?:-arm)?")


def matrix(entries, replicas):
    runners = sorted({runner for entry in entries for runner in entry["runners"]})
    if not 1 <= replicas <= 256 or len(runners) * replicas > 256:
        raise ValueError("QUARANTINE_SOAK_RUNNERS must be positive and produce at most 256 jobs")
    if any(not HOSTED.fullmatch(runner) for runner in runners):
        raise ValueError("Soak requires GitHub-hosted runner labels")
    return {"include": [{"os": runner, "replica": slot}
                        for runner in runners for slot in range(1, replicas + 1)]}


def run_unittest(test_id):
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromName(test_id)
    test, = suite if suite.countTestCases() == 1 else [None]
    if loader.errors or not isinstance(test, unittest.TestCase) or test.id() != test_id:
        return 2
    method_name = test_id.rsplit(".", 1)[-1]
    method = getattr(test, method_name)
    in_test = False
    failed = False

    def tracked_method():
        nonlocal in_test, failed
        in_test = True
        try:
            return method()
        except unittest.SkipTest:
            raise
        except Exception:
            failed = True
            raise
        finally:
            in_test = False

    class Result(unittest.TextTestResult):
        subtest_failed = False

        def addSubTest(self, case, subtest, err):
            if in_test and err is not None:
                self.subtest_failed = True
            super().addSubTest(case, subtest, err)

    setattr(test, method_name, tracked_method)
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    if result.testsRun != 1 or result.expectedFailures or result.unexpectedSuccesses:
        return 2
    if failed or result.subtest_failed:
        return 1
    return 0 if result.wasSuccessful() and not result.skipped else 2


def run_test(entry):
    test_id = entry["test"]
    if entry.get("suite") == "unittest":
        result = subprocess.run([sys.executable, __file__, "unittest", test_id], timeout=300)
        return {0: "pass", 1: "fail"}.get(result.returncode)
    if test_id == BROWSER:
        result = subprocess.run([sys.executable, str(ROOT / "tests" / "browser_fixtures.py"),
                                 "--quarantined-only", "operator-board-fixture.html"], capture_output=True, text=True,
                                encoding="utf-8", timeout=300)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        prefix = "operator-board-fixture.html (1920px, quarantine): "
        if any(line == prefix + "PASS: Staleness does not change collapsed rows"
               for line in result.stdout.splitlines()) and result.returncode == 0:
            return "pass"
        if any(line.startswith(prefix + "FAIL: Staleness does not change collapsed rows")
               for line in result.stdout.splitlines()):
            return "fail"
        return None
    if test_id == ROUTES:
        result = subprocess.run([sys.executable, str(ROOT / "tests" / "browser_fixtures.py"),
                                 "--quarantined-only", "operator-routes-fixture.html"],
                                capture_output=True, text=True, encoding="utf-8", timeout=300)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        prefix = "operator-routes-fixture.html (800px, quarantine): "
        if result.returncode == 0 and prefix + "PASS" in result.stdout.splitlines():
            return "pass"
        if any(line.startswith(prefix + "FAIL") for line in result.stdout.splitlines()):
            return "fail"
        return None
    match = GO_ID.fullmatch(test_id)
    if match:
        package, name = match.groups()
        result = subprocess.run(["go", "test", "-count=1", "-json", "-run", f"^{name}$", package],
                                cwd=ROOT / "server", capture_output=True, text=True, encoding="utf-8",
                                timeout=300, env={**os.environ, "PHALANX_RUN_QUARANTINED_MAINTENANCE_PASS": "1"})
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        terminal = []
        for line in result.stdout.splitlines():
            event = json.loads(line)
            if event.get("Package") == package and event.get("Test") == name:
                if event["Action"] in {"pass", "fail", "skip"}:
                    terminal.append(event["Action"])
        if terminal == ["fail"]:
            return "fail"
        if terminal == ["pass"] and result.returncode == 0:
            return "pass"
        return None
    raise ValueError(f"No soak runner for quarantined test: {test_id}")


def main():
    command = sys.argv[1]
    if command == "unittest":
        return run_unittest(sys.argv[2])
    entries = json.loads((ROOT / ".github" / "quarantine.json").read_text(encoding="utf-8"))["quarantined"]
    if command == "plan":
        jobs = matrix(entries, int(os.environ["SOAK_RUNNERS"]))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"matrix={json.dumps(jobs)}", file=output)
            print(f"has_tests={str(bool(jobs['include'])).lower()}", file=output)
        return 0
    if command != "run":
        raise ValueError(f"Unknown soak command: {command}")
    runner = os.environ["SOAK_OS"]
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    unsuccessful = False
    with open(os.environ["SOAK_OUTPUT"], "w", encoding="utf-8") as output:
        for entry in entries:
            if runner not in entry["runners"]:
                continue
            try:
                outcome = run_test(entry)
            except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                print(f"{entry['test']}: {error}", file=sys.stderr)
                outcome = None
            if outcome is None:
                print(f"{entry['test']}: no attributed result", file=sys.stderr)
                unsuccessful = True
                continue
            print(json.dumps({"test": entry["test"], "runner": runner, "python": python, "outcome": outcome}),
                  file=output, flush=True)
            unsuccessful |= outcome == "fail"
    return int(unsuccessful)


if __name__ == "__main__":
    sys.exit(main())
