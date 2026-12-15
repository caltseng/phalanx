"""Provider quota normalization from recorded supported-source fixtures.

`codex-0.87.0-rate-limits.json` is a live codex-cli 0.87.0 `account/rateLimits/read` result
with its credit balance and reset times sanitized; `codex-rate-limits-by-limit-id.json` is the
multi-bucket example in the Codex app-server reference. `copilot-account-get-quota.json`
follows the documented Copilot SDK `account.getQuota` result fields; no Copilot SDK runtime
was available to record a live one.
"""

from argparse import Namespace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from phalanx import codex_rpc, quota, shift_cli

FIXTURES = Path(__file__).resolve().parent / "quota-fixtures"
OBSERVED = "2026-12-07T15:00:00+00:00"

FAKE_APP_SERVER = r"""
import json, sys
mode, fixture = sys.argv[1], sys.argv[2]
initialized = False
for line in sys.stdin:
    message = json.loads(line)
    if message.get("method") == "initialize":
        reply = {"id": message["id"], "result": {"userAgent": "phalanx/0.87.0 (fixture)"}}
    elif message.get("method") == "initialized":
        initialized = True
        continue
    elif message.get("method") == "account/rateLimits/read":
        assert initialized
        if mode == "exit":
            sys.exit(0)
        reply = ({"id": message["id"], "error": {"code": -32600, "message": "not signed in"}} if mode == "error"
                 else {"id": message["id"], "result": json.load(open(fixture, encoding="utf-8"))})
        print(json.dumps({"method": "account/rateLimits/updated", "params": {}}), flush=True)
        print(json.dumps({"method": "server/request", "id": message["id"]}), flush=True)
    else:
        continue
    print(json.dumps(reply), flush=True)
"""


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class QuotaNormalizationTest(unittest.TestCase):
    def test_codex_single_view_maps_windows_without_credits(self):
        snapshot = quota.codex_rate_limits(load("codex-0.87.0-rate-limits.json"), observed_at=OBSERVED,
                                           source_version="codex-cli 0.87.0")
        self.assertEqual((snapshot["provider"], snapshot["source"], snapshot["status"]),
                         ("openai-codex", "codex_app_server_account_rate_limits", "observed"))
        self.assertEqual([(b["id"], b["used_percent"], b["remaining_percent"], b["window_minutes"])
                          for b in snapshot["buckets"]],
                         [("codex.primary", 3, 97, 300), ("codex.secondary", 23, 77, 10080)])
        self.assertEqual(snapshot["buckets"][0]["resets_at"], "2026-12-07T19:33:11+00:00")
        # Credit balances have no percentage and are never converted into quota.
        self.assertNotIn("credit", json.dumps(snapshot).lower())

    def test_codex_multi_bucket_view_wins_over_single_view(self):
        snapshot = quota.codex_rate_limits(load("codex-rate-limits-by-limit-id.json"), observed_at=OBSERVED)
        self.assertEqual([(b["id"], b["label"], b["remaining_percent"]) for b in snapshot["buckets"]],
                         [("codex.primary", None, 75), ("codex_other.primary", "codex_other", 58)])

    def test_copilot_quota_keeps_unlimited_and_missing_values_null(self):
        snapshot = quota.copilot_account_quota(load("copilot-account-get-quota.json"), observed_at=OBSERVED)
        self.assertEqual((snapshot["provider"], snapshot["source"]), ("github-copilot", "copilot_sdk_account_get_quota"))
        buckets = {b["id"]: b for b in snapshot["buckets"]}
        self.assertEqual(sorted(buckets), ["chat", "completions", "premium_interactions"])
        premium = buckets["premium_interactions"]
        self.assertEqual((premium["remaining_percent"], premium["used"], premium["entitlement"], premium["unlimited"]),
                         (5.0, 285, 300, False))
        self.assertEqual(premium["resets_at"], "2027-01-01T00:00:00+00:00")
        self.assertEqual((buckets["chat"]["unlimited"], buckets["chat"]["remaining_percent"],
                          buckets["chat"]["entitlement"]), (True, None, None))
        self.assertIsNone(buckets["completions"]["resets_at"])
        snake = quota.copilot_account_quota({"quota_snapshots": {"chat": {"remaining_percentage": 40}}},
                                            observed_at=OBSERVED)
        self.assertEqual(snake["buckets"][0]["remaining_percent"], 40)

    def test_unavailable_sources_report_a_reason_and_no_estimate(self):
        for snapshot in (quota.codex_rate_limits({"rateLimits": None}, observed_at=OBSERVED),
                         quota.copilot_account_quota({"quotaSnapshots": {}}, observed_at=OBSERVED),
                         quota.unavailable(quota.provider_for("copilot-app"), "No supported quota source")):
            with self.subTest(snapshot=snapshot["source"]):
                self.assertEqual((snapshot["status"], snapshot["buckets"]), ("unavailable", []))
                self.assertTrue(snapshot["reason"])
        self.assertEqual(quota.provider_for("copilot-app"), "github-copilot")


class CodexCollectorTest(unittest.TestCase):
    def collect(self, mode, *, via_shift=False):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "app_server.py"
            script.write_text(FAKE_APP_SERVER, encoding="utf-8")
            command = [sys.executable, str(script), mode, str(FIXTURES / "codex-0.87.0-rate-limits.json")]
            if via_shift:
                api = Mock(side_effect=lambda route, *, body, method: body)
                return shift_cli._quota_command(api, {"codex_app_server": command},
                                                Namespace(codex_app_server=True, captain="captain"))
            return quota.collect_codex(command, timeout=30)

    def test_reads_rate_limits_over_app_server_stdio(self):
        snapshot = self.collect("ok", via_shift=True)
        self.assertEqual((snapshot["status"], snapshot["source_version"]), ("observed", "codex-cli 0.87.0"))
        self.assertEqual([b["remaining_percent"] for b in snapshot["buckets"]], [97, 77])

    def test_collection_stops_at_the_monotonic_deadline(self):
        with patch.object(codex_rpc, "time", Mock(monotonic=Mock(side_effect=[10, 41]))):
            snapshot = self.collect("ok")
        self.assertEqual(snapshot["status"], "unavailable")
        self.assertIn("did not answer initialize in time", snapshot["reason"])

    def test_app_server_failures_are_unavailable(self):
        for mode, reason in (("error", "not signed in"), ("exit", "exited before answering")):
            with self.subTest(mode=mode):
                snapshot = self.collect(mode)
                self.assertEqual((snapshot["status"], snapshot["buckets"]), ("unavailable", []))
                self.assertIn(reason, snapshot["reason"])
        missing = quota.collect_codex([str(Path(tempfile.gettempdir()) / "phalanx-no-codex.exe"), "app-server"])
        self.assertEqual(missing["status"], "unavailable")
        self.assertIn("Cannot start codex app-server", missing["reason"])


if __name__ == "__main__":
    unittest.main()
