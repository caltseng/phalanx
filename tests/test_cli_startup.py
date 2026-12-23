import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from phalanx.__main__ import main
from phalanx.api_client import APIError


class CLIStartupTest(unittest.TestCase):
    def test_inspect_does_not_load_validation_or_subprocess(self):
        result = subprocess.run(
            [sys.executable, "-c", """
import sys
from phalanx.__main__ import main
from phalanx.api_client import APIClient

def fake_call(self, route):
    assert route == "/v1/items/example", route
    return {"id": "example"}

APIClient.call = fake_call
sys.argv = ["phalanx", "inspect", "example"]
main()
for module in ("pydantic", "subprocess", "phalanx.validation"):
    assert module not in sys.modules, module
"""],
            env={**os.environ, "PHALANX_OWNER_TOKEN": "test-owner"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"id": "example"})


class EditCLITest(unittest.TestCase):
    def setUp(self):
        self.item = {"id": "item", "goal": "old", "acceptance_criteria": ["old"],
                     "execution": {"id": "execution", "version": 3, "state": {"status": "queued"}}}
        self.api = self.enterContext(patch("phalanx.__main__.APIClient")).return_value.call
        self.enterContext(patch.dict(os.environ, {"PHALANX_OWNER_TOKEN": "test-owner"}))
        self.enterContext(patch.object(sys, "argv", ["phx", "edit", "item", "--add-accept", "new"]))
        self.output = self.enterContext(patch("phalanx.__main__.print_json"))

    def test_stale_patch_is_not_rebased(self):
        self.api.side_effect = [self.item, APIError("Execution or state version has changed", 409)]
        stderr = self.enterContext(patch("sys.stderr"))
        with self.assertRaises(SystemExit) as stopped:
            main()
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn("version has changed", stderr.write.call_args.args[0])
        self.assertIn("phx inspect item", stderr.write.call_args.args[0])
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.api.call_args.kwargs["body"]["expected_version"], 3)
        self.output.assert_not_called()

    def test_nonqueued_item_is_never_patched(self):
        for status in ("running", "completed"):
            with self.subTest(status=status), patch("sys.stderr") as stderr:
                self.api.reset_mock()
                self.item["execution"]["state"]["status"] = status
                self.api.return_value = self.item
                with self.assertRaises(SystemExit) as stopped:
                    main()
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn(f"is {status}, not queued", stderr.write.call_args.args[0])
                self.api.assert_called_once_with("/v1/items/item")

    def test_lost_response_retries_the_exact_patch(self):
        saved = {**self.item, "acceptance_criteria": ["old", "new"]}
        self.api.side_effect = [self.item, APIError("connection lost"), saved]
        main()
        _, initial, retry = self.api.call_args_list
        self.assertEqual(initial, retry)
        self.assertEqual(retry.kwargs["method"], "PATCH")
        self.assertTrue(retry.kwargs["key"])
        self.output.assert_called_once_with({
            "id": "item", "execution": saved["execution"], "changes": {
                "acceptance_criteria": {"before": ["old"], "after": ["old", "new"]},
            },
        })

    def test_uncertain_edit_reports_the_original_fence_and_refuses_a_replacement_execution(self):
        self.api.side_effect = [self.item, APIError("connection lost"), APIError("connection lost")]
        stderr = self.enterContext(patch("sys.stderr"))
        with self.assertRaises(SystemExit):
            main()
        self.assertIn("Edit outcome is unknown for execution execution at version 3", stderr.write.call_args.args[0])
        self.assertIn("Do not rerun", stderr.write.call_args.args[0])
        self.api.reset_mock()
        self.api.side_effect = None
        self.api.return_value = {**self.item, "execution": {**self.item["execution"], "id": "rerun"}}
        with patch.object(sys, "argv", [*sys.argv, "--execution", "execution", "--version", "3"]):
            with self.assertRaises(SystemExit):
                main()
        self.api.assert_called_once_with("/v1/items/item")
        self.assertIn("execution or version changed", stderr.write.call_args.args[0])
        self.output.assert_not_called()
