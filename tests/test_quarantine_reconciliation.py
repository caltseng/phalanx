import io
import json
import unittest
import zipfile
from unittest.mock import Mock

from phalanx.quarantine import batch_results, observe


def artifact(rows):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("quarantine-soak.jsonl", "\n".join(map(json.dumps, rows)))
    return result.getvalue()


class QuarantineReconciliationTest(unittest.TestCase):
    def test_waits_for_earlier_batch_and_shares_exact_evidence(self):
        sha = "a" * 40
        created = "2026-12-31T12:00:00Z"
        github = Mock()
        github.is_on_branch.side_effect = lambda fix, head: fix == head
        runs = [
            {"id": number, "run_number": number, "head_branch": "main", "event": "schedule",
             "head_sha": head, "created_at": created, "status": status, "run_attempt": attempt}
            for number, head, status, attempt in [(4, sha, "completed", 1), (3, sha, "completed", 2),
                                                  (2, sha, "in_progress", 1), (1, "b" * 40, "completed", 1)]
        ]
        github.quarantine_runs.return_value = runs
        github.quarantine_artifacts.side_effect = lambda number: {
            2: [],
            3: [{"name": "quarantine-soak-windows-latest-1", "id": 30}],
            4: [{"name": "quarantine-soak-windows-latest-1", "id": 40}],
        }[number]
        github.quarantine_archive.side_effect = lambda number: artifact([
            {"test": "test_a", "runner": "windows-latest", "python": "3.12",
             "outcome": "fail" if number == 30 else "pass"},
            {"test": "test_b", "runner": "windows-latest", "python": "3.12", "outcome": "pass"},
        ])

        def record(path, body):
            failed = any(row["outcome"] == "fail" for row in body["results"])
            return {"version": body["expected_version"] + 1,
                    "state": {"status": "queued" if failed else "waiting_for_external"}}

        def monitor(test):
            return {"repository_id": "repo", "item_id": test, "id": f"exec-{test}", "version": 1,
                    "quarantine_soak": {"fix": sha, "merged_at": created, "last_run_number": 0,
                                        "tests": [{"test": test, "runner": "windows-latest"}]}}

        call = Mock(side_effect=record)
        self.assertEqual(observe(call, github, monitor("test_a"), {}), 0)
        call.assert_not_called()
        github.quarantine_artifacts.assert_not_called()

        runs[2]["status"] = "completed"
        cache = {}
        self.assertEqual(observe(call, github, monitor("test_a"), cache), 1)
        self.assertEqual(observe(call, github, monitor("test_b"), cache), 2)
        payloads = [args.args[1] for args in call.call_args_list]
        self.assertEqual([(p["run_id"], p["attempt"], p["expected_version"]) for p in payloads],
                         [(3, 1, 1), (3, 1, 1), (4, 1, 2)])
        self.assertEqual([[r["test"] for r in p["results"]] for p in payloads],
                         [["test_a"], ["test_b"], ["test_b"]])
        self.assertEqual(payloads[0]["results"][0],
                         {"test": "test_a", "runner": "windows-latest", "replica": 1, "outcome": "fail"})
        self.assertEqual([c.args for c in github.quarantine_artifacts.call_args_list], [(2,), (3,), (4,)])
        self.assertEqual(github.quarantine_runs.call_count, 2)

    def test_result_runner_must_match_its_replica_artifact(self):
        github = Mock()
        github.quarantine_artifacts.return_value = [{"name": "quarantine-soak-windows-latest-1", "id": 7}]
        github.quarantine_archive.return_value = artifact([
            {"test": "test_a", "runner": "ubuntu-latest", "python": "3.12", "outcome": "pass"},
        ])
        with self.assertRaisesRegex(ValueError, "Invalid or duplicate quarantine test result"):
            batch_results(github, 1)

    def test_wrong_windows_python_version_cannot_count(self):
        github = Mock()
        github.quarantine_artifacts.return_value = [{"name": "quarantine-soak-windows-latest-1", "id": 7}]
        github.quarantine_archive.return_value = artifact([
            {"test": "test_a", "runner": "windows-latest", "python": "3.14", "outcome": "pass"},
        ])
        with self.assertRaisesRegex(ValueError, "Python version does not match blocking CI"):
            batch_results(github, 1)
