"""Run one deterministic shard of the test suite: python tests/shard.py INDEX TOTAL.

Tests are discovered as `python -m unittest discover -s tests` does, then
sorted by test ID and assigned round-robin.
Every test runs in exactly one of the TOTAL shards.
"""

import argparse
import faulthandler
import json
from pathlib import Path
import sys
import unittest


def _flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _flatten(test)
        else:
            yield test


def select(tests, index: int, total: int) -> list:
    if not 1 <= index <= total:
        raise ValueError("INDEX must be between 1 and TOTAL")
    return sorted(tests, key=lambda test: test.id())[index - 1::total]


def quarantine(tests, entries, runner):
    active = {entry["test"]: entry["item"] for entry in entries
              if entry.get("suite") == "unittest" and runner in entry.get("runners", [])}
    unknown = active.keys() - {test.id() for test in tests}
    if unknown:
        raise ValueError(f"Quarantined test IDs were not discovered: {', '.join(sorted(unknown))}")
    return active


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=int, help="1-based shard number")
    parser.add_argument("total", type=int, help="number of shards")
    parser.add_argument("--runner", help="apply quarantine tags for this CI runner class")
    parser.add_argument("--quarantined-only", action="store_true", help="run only tests quarantined on --runner")
    parser.add_argument(
        "--timeout", type=float, metavar="SECONDS",
        help="dump every thread's stack and exit 1 if the shard is still running after SECONDS",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.index <= args.total:
        parser.error("INDEX must be between 1 and TOTAL")
    if args.quarantined_only and not args.runner:
        parser.error("--quarantined-only requires --runner")
    if args.timeout is not None:
        if args.timeout <= 0:
            parser.error("--timeout must be positive")
        # Fail the step before the CI job limit so a hang keeps its log and names the stuck test.
        faulthandler.dump_traceback_later(args.timeout, exit=True)
    # Import failures become failing tests here, so they still fail some shard.
    tests = list(_flatten(unittest.defaultTestLoader.discover(str(Path(__file__).parent))))
    selected = select(tests, args.index, args.total)
    if args.runner:
        registry = Path(__file__).resolve().parents[1] / ".github" / "quarantine.json"
        try:
            entries = json.loads(registry.read_text(encoding="utf-8"))["quarantined"]
            active = quarantine(tests, entries, args.runner)
        except ValueError as error:
            parser.error(str(error))
        for test in selected:
            if test.id() in active:
                action = "Running" if args.quarantined_only else "Excluding"
                print(f"{action} {test.id()}: quarantined: phalanx item {active[test.id()]}", flush=True)
        selected = [test for test in selected if (test.id() in active) == args.quarantined_only]
    print(f"Shard {args.index}/{args.total}: {len(selected)} of {len(tests)} tests", flush=True)
    if not selected:
        print("No tests selected; use fewer shards", file=sys.stderr)
        return 1
    result = unittest.TextTestRunner(verbosity=2, durations=0).run(unittest.TestSuite(selected))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
