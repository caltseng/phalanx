import json
import io
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import quarantine_soak as soak


class SoakTest(unittest.TestCase):
    def test_unittest_outcomes_distinguish_test_body_from_setup(self):
        methods = {
            "test_subtest": lambda case: self._fail_subtest(case),
            "test_exception": lambda _: int("not a number"),
            "test_pass": lambda _: None,
        }
        for method, expected in [("test_subtest", 1), ("test_exception", 1),
                                 ("test_pass", 0), ("test_setup", 2)]:
            with self.subTest(method=method), redirect_stderr(io.StringIO()):
                if method == "test_setup":
                    case = type("Example", (unittest.TestCase,),
                                {"setUp": lambda case: case.fail("setup"),
                                 method: lambda _: None})(method)
                else:
                    case = type("Example", (unittest.TestCase,), methods)(method)
                with patch.object(unittest.TestLoader, "loadTestsFromName",
                                  return_value=unittest.TestSuite([case])):
                    self.assertEqual(soak.run_unittest(case.id()), expected)

    @staticmethod
    def _fail_subtest(case):
        with case.subTest(replica=1):
            case.fail("in test")

    def test_matrix_allocates_fresh_replicas_once_per_runner(self):
        jobs = soak.matrix([{"runners": ["windows-latest", "ubuntu-latest"]},
                            {"runners": ["windows-latest"]}], 10)["include"]
        self.assertEqual(len(jobs), 20)
        self.assertEqual({(job["os"], job["replica"]) for job in jobs},
                         {(runner, slot) for runner in ("windows-latest", "ubuntu-latest")
                          for slot in range(1, 11)})
        self.assertEqual(soak.matrix([], 10), {"include": []})
        with self.assertRaises(ValueError):
            soak.matrix([{"runners": ["self-hosted"]}], 10)
        with self.assertRaises(ValueError):
            soak.matrix([{"runners": ["windows-latest", "ubuntu-latest"]}], 129)

    def test_go_requires_exact_terminal_test_event(self):
        package = "github.com/caltseng/phalanx/server/internal/httpapi"
        entry = {"test": package + "::TestExample"}
        for test, action, code, expected in [
            (None, "pass", 0, None),
            ("TestOther", "fail", 1, None),
            ("TestExample", "skip", 0, None),
            ("TestExample", "fail", 1, "fail"),
            ("TestExample", "pass", 0, "pass"),
        ]:
            with self.subTest(test=test, action=action):
                event = json.dumps({"Package": package, "Test": test, "Action": action})
                with patch.object(soak.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], code, event, "")), patch("builtins.print"):
                    self.assertEqual(soak.run_test(entry), expected)

    def test_browser_fixture_failure_must_name_the_quarantined_assertion(self):
        prefix = "operator-board-fixture.html (1920px, quarantine): "
        for message, expected in [
            ("FAIL: An earlier assertion", None),
            ("FAIL: Staleness does not change collapsed rows (before: ...)", "fail"),
        ]:
            with self.subTest(message=message):
                with patch.object(soak.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, prefix + message, "")), patch("builtins.print"):
                    self.assertEqual(soak.run_test({"test": soak.BROWSER}), expected)

    def test_routes_fixture_requires_its_own_result(self):
        prefix = "operator-routes-fixture.html (800px, quarantine): "
        for output, code, expected in [
            (prefix + "PASS", 0, "pass"),
            (prefix + "PASS", 1, None),
            (prefix + "FAIL - Timed out", 1, "fail"),
            ("operator-board-fixture.html (1920px): PASS", 0, None),
        ]:
            with self.subTest(output=output, code=code):
                with patch.object(soak.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], code, output, "")), patch("builtins.print"):
                    self.assertEqual(soak.run_test({"test": soak.ROUTES}), expected)
