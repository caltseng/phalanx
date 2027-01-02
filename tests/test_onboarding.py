import errno
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from http.client import RemoteDisconnected
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from phalanx.api_client import APIClient, APIError, NoRedirect
from phalanx.github import CommitChecks, GitHubClient
from phalanx.onboarding import discover_ready_checks, onboard
from fixtures import OWNER, RUNNER, SharedServerFixture, git
from github_fixtures import API, response


class OnboardingTests(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.remote = self.directory / "remote.git"
        source = self.directory / "source"
        git(self.directory, "init", "--bare", "--initial-branch=trunk", str(self.remote))
        git(self.directory, "init", "--initial-branch=trunk", str(source))
        for key, value in (("user.name", "Phalanx tests"), ("user.email", "tests@example.invalid"),
                           ("commit.gpgSign", "false"), ("core.hooksPath", str(self.directory / "no-hooks"))):
            git(source, "config", key, value)
        (source / "README").write_text("hello\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "base")
        git(source, "push", str(self.remote), "trunk")
        self.config = self.directory / "captain.json"
        self.policy = self.directory / "validation.json"
        self.config.write_text(json.dumps({
            "base_url": self.url, "reconciler_id": "desk", "validation_policy": str(self.policy),
            "repositories": {"other": {"checkout": "x", "base_branch": "main",
                                       "host_id": "local", "project_id": "p0"}},
        }), encoding="utf-8")
        self.checkout = self.directory / "clones" / "repo"

    def onboard(self, **options):
        found = []

        def discover(remote, base, token):
            found.append((remote, base, token))
            return [{"name": "test", "kind": "check_run", "app_id": 15368}], "1 found"
        return onboard(self.config, self.directory / "state", "repo", discover=discover, **options), found

    def statuses(self, report):
        return {step["step"]: step["status"] for step in report["steps"]}

    def test_onboards_codex_without_project_or_host(self):
        self.assert_onboards_by_path("codex")

    def test_onboards_claude_code_without_project_or_host(self):
        self.assert_onboards_by_path("claude-code")

    def assert_onboards_by_path(self, runtime):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["runtime"] = runtime
        self.config.write_text(json.dumps(config), encoding="utf-8")
        report, found = self.onboard(remote=str(self.remote), checkout=str(self.checkout),
                                     owner_token=OWNER, runner_token=RUNNER, github_token="gh")
        self.assertEqual(self.statuses(report), {
            "registration": "done", "checkout": "done", "runtime_project": "ok", "mapping": "done",
            "validation": "missing", "head_branch_deletion": "manual", "owner_trust": "manual"})
        self.assertFalse(report["complete"])
        self.assertIn("set local_checks", report["steps"][4]["detail"])
        self.assertEqual(found, [(str(self.remote), "trunk", "gh")])
        self.assertEqual(self.get("/v1/repositories", RUNNER)[1][0]["id"], "repo")
        self.assertTrue((self.checkout / "README").exists())
        config = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(config["repositories"]["repo"], {
            "checkout": str(self.checkout), "base_branch": "trunk"})
        self.assertEqual(config["repositories"]["other"], {
            "checkout": "x", "base_branch": "main", "host_id": "local", "project_id": "p0"})
        policy = json.loads(self.policy.read_text(encoding="utf-8"))
        self.assertEqual(policy["repositories"]["repo"], {
            "local_checks": None, "draft_checks": [],
            "ready_checks": [{"name": "test", "kind": "check_run", "app_id": 15368}]})

        policy["repositories"]["repo"]["local_checks"] = []
        self.policy.write_text(json.dumps(policy), encoding="utf-8")
        report, found = self.onboard(runner_token=RUNNER)
        self.assertTrue(report["complete"])
        self.assertEqual(found, [])
        self.assertEqual(set(self.statuses(report).values()), {"ok", "manual"})

    def test_workspace_runtime_writes_mapping_before_shared_workspace_is_configured(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config.update(runtime="copilot-app", session_workspace="SET_NATIVE_WORKSPACE")
        self.config.write_text(json.dumps(config), encoding="utf-8")
        report, _ = self.onboard(remote=str(self.remote), checkout=str(self.checkout), owner_token=OWNER)
        details = {step["step"]: step for step in report["steps"]}
        self.assertEqual(details["mapping"]["status"], "done")
        self.assertEqual(details["runtime_project"]["status"], "missing")
        self.assertIn("session_workspace", details["runtime_project"]["detail"])

        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["session_workspace"] = "shared-worktrees"
        self.config.write_text(json.dumps(config), encoding="utf-8")
        report, _ = self.onboard(runner_token=RUNNER)
        self.assertEqual(self.statuses(report)["runtime_project"], "ok")
        self.assertEqual(self.statuses(report)["mapping"], "ok")

    def test_reports_each_missing_step_without_partial_mapping(self):
        report, _ = self.onboard(remote=str(self.remote), checkout=str(self.checkout), runner_token=RUNNER)
        self.assertFalse(report["complete"])
        details = {step["step"]: step for step in report["steps"]}
        self.assertIn("python -m phalanx register repo", details["registration"]["detail"])
        self.assertEqual(details["checkout"]["status"], "missing")
        self.assertEqual(details["mapping"]["status"], "missing")
        self.assertNotIn("repo", json.loads(self.config.read_text(encoding="utf-8"))["repositories"])
        self.assertFalse(self.checkout.exists())

        self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/o/r"})
        report, _ = self.onboard(remote=str(self.remote), runner_token=RUNNER)
        self.assertIn("is registered with remote https://github.com/o/r", report["steps"][0]["detail"])

    def test_onboard_verifies_head_branch_deletion_on_the_registered_github_repo(self):
        self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "git@github.com:Owner/Project.git"})
        for data, token, status, detail in (
            ({}, None, "missing", "Set PHALANX_GITHUB_TOKEN"),
            ({}, "gh", "missing", "Contents: write for a fine-grained token"),
            ({"delete_branch_on_merge": False}, "gh", "missing",
             "gh api --hostname github.com -X PATCH repos/owner/project -F delete_branch_on_merge=true"),
            ({"delete_branch_on_merge": True}, "gh", "ok", "enabled on owner/project"),
        ):
            with self.subTest(data=data, token=token):
                send = Mock(return_value=response(data))
                with patch("phalanx.onboarding.GitHubClient", side_effect=lambda *args, **kwargs:
                           GitHubClient(*args, transport=send, **kwargs)):
                    report, _ = self.onboard(runner_token=RUNNER, github_token=token)
                branch_step = next(s for s in report["steps"] if s["step"] == "head_branch_deletion")
                self.assertEqual(branch_step["status"], status)
                self.assertIn(detail, branch_step["detail"])
                if token:
                    send.assert_called_once()
                    request = send.call_args.args[0]
                    self.assertEqual((request.method, request.full_url, request.get_header("Authorization")),
                                     ("GET", f"{API}/repos/owner/project", "Bearer gh"))
                else:
                    send.assert_not_called()


class DiscoveryTests(unittest.TestCase):
    def test_api_clients_share_url_validation_and_refuse_redirects(self):
        for url in ("http://example.com", "https://u:p@example.com", "https://example.com?x=1"):
            with self.subTest(url=url), self.assertRaises(APIError):
                APIClient(url, "token")
        for code in (301, 302, 303, 307, 308):
            self.assertIsNone(NoRedirect().redirect_request(None, None, code, "", {}, "https://other"))

    def test_writer_transport_preserves_method_body_key_and_timeout(self):
        with patch("phalanx.api_client.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"ok": true}')
            self.assertEqual(APIClient("http://[::1]:8000/", "token").call("/v1/writer",
                                     body={"phase": "building"}, method="PATCH", key="retry"), {"ok": True})
        call = opener.return_value.open.call_args
        sent = call.args[0]
        self.assertEqual((sent.full_url, sent.get_method(), json.loads(sent.data)),
                         ("http://[::1]:8000/v1/writer", "PATCH", {"phase": "building"}))
        self.assertEqual((sent.get_header("Authorization"), sent.get_header("Idempotency-key")),
                         ("Bearer token", "retry"))
        self.assertEqual(call.kwargs["timeout"], 30)

    def test_api_client_only_retries_explicit_store_busy_http_errors(self):
        busy = HTTPError("http://localhost:8000/v1/items", 503, "Busy",
                         {"Retry-After": "1"},
                         io.BytesIO(b'{"detail":"SQLite store busy waiting for write admission; '
                                    b'retry the same request"}'))
        with patch("phalanx.api_client.build_opener") as opener, \
                patch("phalanx.api_client.time.sleep") as sleep:
            opener.return_value.open.side_effect = [busy, io.BytesIO(b'{"ok": true}')]
            result = APIClient("http://localhost:8000", "token").call(
                "/v1/items", {"goal": "report"}, method="POST", key="same-request")
        self.assertEqual(result, {"ok": True})
        calls = opener.return_value.open.call_args_list
        self.assertEqual(len(calls), 2)
        first, second = (call.args[0] for call in calls)
        self.assertEqual((first.full_url, first.get_method(), first.data),
                         (second.full_url, second.get_method(), second.data))
        self.assertEqual(
            (first.get_header("Authorization"), first.get_header("Content-type"),
             first.get_header("Idempotency-key")),
            (second.get_header("Authorization"), second.get_header("Content-type"),
             second.get_header("Idempotency-key")),
        )
        sleep.assert_called_once_with(1)

        with patch("phalanx.api_client.build_opener") as opener, \
                patch("phalanx.api_client.time.sleep") as sleep:
            opener.return_value.open.side_effect = HTTPError(
                "http://localhost:8000/v1/items", 503, "Unavailable",
                {"Retry-After": "1"}, io.BytesIO(b'{"detail":"upstream unavailable"}'))
            with self.assertRaises(APIError):
                APIClient("http://localhost:8000", "token").call("/v1/items")
        opener.return_value.open.assert_called_once()
        sleep.assert_not_called()

    def test_cold_transport_failures_do_not_replay_keyed_writes(self):
        url = "http://localhost:8000/v1/items"
        failures = [
            (HTTPError(url, status, "Unavailable", {"Retry-After": "1"},
                       io.BytesIO(b'{"detail":"upstream unavailable"}')), f"HTTP {status}")
            for status in (401, 403, 429, 503, 504)
        ] + [
            (RemoteDisconnected("before response"), "acceptance is unknown"),
            (TimeoutError("caller deadline"), "acceptance is unknown"),
        ]
        for failure, message in failures:
            with self.subTest(failure=failure), patch("phalanx.api_client.build_opener") as opener, \
                    patch("phalanx.api_client.time.sleep") as sleep:
                send = opener.return_value.open
                send.side_effect = failure
                with self.assertRaisesRegex(APIError, message):
                    APIClient("http://localhost:8000", "token", timeout=10).call(
                        "/v1/items", {"goal": "report"}, method="POST", key="cold-write")
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["timeout"], 10)
                self.assertEqual(send.call_args.args[0].get_header("Idempotency-key"), "cold-write")
                sleep.assert_not_called()

    def test_connection_reset_replays_safe_requests_once(self):
        for method, body, key, reset in (
            (None, None, None, ConnectionResetError(errno.ECONNRESET, "reset")),
            ("PUT", {"state": "active"}, None, ConnectionResetError(0, "reset", None, 10054)),
            ("PATCH", {"version": 1}, "same-request", URLError(ConnectionResetError("reset"))),
        ):
            with self.subTest(method=method), patch("phalanx.api_client.time.sleep") as sleep:
                client = APIClient("http://localhost:8000", "token")
                client.opener.open = Mock(side_effect=[reset, io.BytesIO(b'{"ok": true}')])
                self.assertEqual(client.call("/v1/resource", body, method=method, key=key), {"ok": True})
                first, second = (call.args[0] for call in client.opener.open.call_args_list)
                self.assertEqual((first.full_url, first.get_method(), first.data, first.headers),
                                 (second.full_url, second.get_method(), second.data, second.headers))
                sleep.assert_called_once_with(0.25)

    def test_two_connection_resets_report_api_unavailable(self):
        with patch("phalanx.api_client.time.sleep") as sleep:
            client = APIClient("http://localhost:8000", "token")
            last_reset = ConnectionResetError(errno.ECONNRESET, "second reset")
            client.opener.open = Mock(side_effect=[ConnectionResetError("first reset"), last_reset])
            with self.assertRaisesRegex(APIError, "Phalanx API unavailable.*second reset") as error:
                client.call("/v1/resource")
            self.assertIsNone(error.exception.status)
            self.assertIs(error.exception.__cause__, last_reset)
            self.assertEqual(client.opener.open.call_count, 2)
            sleep.assert_called_once_with(0.25)

    def test_connection_reset_does_not_replay_unkeyed_post(self):
        with patch("phalanx.api_client.time.sleep") as sleep:
            client = APIClient("http://localhost:8000", "token")
            client.opener.open = Mock(side_effect=ConnectionResetError("reset"))
            with self.assertRaisesRegex(APIError, "acceptance is unknown"):
                client.call("/v1/items", {"goal": "report"})
            client.opener.open.assert_called_once()
            sleep.assert_not_called()

    def test_transport_preserves_unicode_and_reports_invalid_responses(self):
        payload = {"note": "\u6f22\u5b57 \U0001f6e1"}
        with patch("phalanx.api_client.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(
                json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            self.assertEqual(APIClient("http://localhost:8000", "token", timeout=10).call(
                "/v1/items", payload), payload)
            sent = opener.return_value.open.call_args
            self.assertEqual(json.loads(sent.args[0].data.decode("utf-8")), payload)
            self.assertEqual(sent.kwargs["timeout"], 10)
            for data in (b"not json", b'"\xff"'):
                opener.return_value.open.return_value = io.BytesIO(data)
                with self.subTest(data=data), self.assertRaisesRegex(APIError, "acceptance is unknown"):
                    APIClient("http://localhost:8000", "token").call("/v1/items", payload)

    def test_proposes_deduplicated_ready_checks_from_base_tip(self):
        tip = "a" * 40
        runs = ({"name": "test", "app": {"id": 15368}}, {"name": "test", "app": {"id": 15368}},
                {"name": "lint", "app": {"id": 7}},
                {"name": "Quarantine soak / Plan", "app": {"id": 15368}},
                {"name": "Quarantine soak / Runner (windows-latest, 1)", "app": {"id": 15368}})
        with patch.object(GitHubClient, "get_branch_tip", return_value=tip), \
                patch.object(GitHubClient, "get_commit_checks",
                             return_value=CommitChecks(tip, runs, ({"context": "ci/legacy"},))):
            checks, detail = discover_ready_checks("https://github.com/o/r.git", "main", "token")
        self.assertEqual(checks, [{"name": "test", "kind": "check_run", "app_id": 15368},
                                  {"name": "lint", "kind": "check_run", "app_id": 7},
                                  {"name": "ci/legacy", "kind": "status"}])
        self.assertIn("3 found on main", detail)
        self.assertEqual(discover_ready_checks("https://github.com/o/r", "main", None)[0], None)


if __name__ == "__main__":
    unittest.main()
