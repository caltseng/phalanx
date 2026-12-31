import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

from shard import quarantine, select

_HANGING_SHARD = textwrap.dedent("""
    import sys, threading, unittest
    import shard

    class Hang(unittest.TestCase):
        def test_hangs_forever(self):
            threading.Event().wait()

    unittest.defaultTestLoader.discover = lambda *_: unittest.TestSuite([Hang("test_hangs_forever")])
    sys.exit(shard.main(["1", "1", "--timeout", "1"]))
""")


class _Test:
    def __init__(self, test_id):
        self._id = test_id

    def id(self):
        return self._id


class ShardTest(unittest.TestCase):
    def test_quarantine_matches_exact_test_in_suite_on_named_runner(self):
        tests = [_Test("test_writer.Base.test_register"), _Test("test_other.Derived.test_register")]
        entries = [
            {"test": tests[0].id(), "item": "work-item", "suite": "unittest", "runners": ["windows-latest"]},
            {"test": "operator-fixture.html (1920px): assertion", "item": "browser-item", "runners": ["windows-latest"]},
        ]
        self.assertEqual(quarantine(tests, entries, "windows-latest"), {tests[0].id(): "work-item"})
        self.assertEqual(quarantine(tests, entries, "ubuntu-latest"), {})
        with self.assertRaisesRegex(ValueError, "were not discovered"):
            quarantine(tests[1:], entries, "windows-latest")

    def test_shards_run_every_test_exactly_once(self):
        tests = [_Test(f"test_{name}") for name in "gdbface"]
        for total in (1, 3, 10):
            with self.subTest(total=total):
                selected = [test.id() for index in range(1, total + 1)
                            for test in select(tests, index, total)]
                self.assertCountEqual(selected, [test.id() for test in tests])

    def test_shards_are_round_robin_in_test_id_order(self):
        tests = [_Test(f"test_{name}") for name in "gdbface"]
        expected = [["test_a", "test_d", "test_g"], ["test_b", "test_e"], ["test_c", "test_f"]]
        for index, ids in enumerate(expected, 1):
            with self.subTest(index=index):
                self.assertEqual([test.id() for test in select(tests, index, 3)], ids)
                self.assertEqual([test.id() for test in select(reversed(tests), index, 3)], ids)

    def test_invalid_shard_numbers_are_rejected(self):
        for index, total in ((0, 3), (4, 3), (1, 0), (1, -1)):
            with self.subTest(index=index, total=total), self.assertRaises(ValueError):
                select([], index, total)

    def test_timeout_dumps_the_hanging_test_and_fails(self):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent), "PYTHONUNBUFFERED": "1"}
        result = subprocess.run(
            [sys.executable, "-c", _HANGING_SHARD],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Timeout", result.stderr)
        self.assertIn("test_hangs_forever", result.stderr)


if __name__ == "__main__":
    unittest.main()
