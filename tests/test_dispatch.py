"""Direct dispatch settings and visible intake."""

import json
import unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fixtures import (
    OWNER, RUNNER, SharedServerFixture, connect, digest, initialize, run_cli)
from phalanx import quota
from phalanx.__main__ import _dispatch, build_parser
from phalanx.api_client import APIClient, APIError


class OwnerDispatchCliTest(unittest.TestCase):
    def test_owner_dispatch_prints_once_and_quotes_complete_path_segments(self):
        identifier = "part/ %?#"
        encoded = "part%2F%20%25%3F%23"
        for arguments, route in (
                (["inspect", identifier], f"/v1/items/{encoded}"),
                (["reply", identifier, identifier, "answer", "--version", "3", "--key", "reply"],
                 f"/v1/items/{encoded}/executions/{encoded}/reply"),
                (["cancel", identifier, "--reason", "stop"],
                 f"/v1/items/{encoded}/executions/{encoded}/cancel"),
                (["inbox", "--limit", "2", "--after-id", identifier],
                 "/v1/owner/inbox?limit=2&after_time=&after_id=part%2F+%25%3F%23"),
                (["register", "repo", "https://example.test/repo"], "/v1/repositories"),
                (["intake", "repo", "goal", "--after", "upstream:report"], "/v1/items")):
            response = {"execution": {"id": identifier, "version": 3}}
            with (self.subTest(command=arguments[0]), mock.patch("phalanx.__main__.APIClient") as client):
                client.return_value.call.return_value = response
                result = run_cli(arguments, env={"PHALANX_OWNER_TOKEN": OWNER})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), response)
                self.assertEqual(client.return_value.call.call_args.args[0], route)
                if arguments[0] == "cancel":
                    self.assertEqual(client.return_value.call.call_args.kwargs["key"], f"cancel-{identifier}-3")
                if arguments[0] == "intake":
                    self.assertEqual(client.return_value.call.call_args.kwargs["body"]["dependencies"],
                                     [{"upstream_id": "upstream", "milestone": "report"}])


class DispatchTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/e/r.git"})

    def test_dispatch_cli_surfaces_server_validation_without_changing_pause(self):
        api = APIClient(self.url, OWNER).call
        for arguments, field in (
            (["quota-threshold", "100"], ["quota_pause_percent"]),
            (["quota-threshold", "1.5"], ["quota_pause_percent"]),
            (["pause", "--runtime", "codex"], ["pause_scope", "reason"]),
            (["pause", "--account", "acct", "--reason", "hold"], ["pause_scope", "runtime"]),
            (["resume", "--runtime", ""], ["resume_scope", "runtime"]),
        ):
            with self.subTest(arguments=arguments):
                args = build_parser().parse_args(["dispatch", *arguments])
                with self.assertRaises(APIError) as error:
                    _dispatch(api, args)
                self.assertEqual(error.exception.status, 422)
                issues = json.loads(error.exception.detail)["detail"]
                self.assertEqual(issues[0]["loc"], ["body", *field])
        settings = api("/v1/dispatch/settings")
        self.assertFalse(settings["paused"])
        self.assertEqual(settings["paused_scopes"], [])
        self.assertIsNone(settings["quota_pause_percent"])

    def test_settings_method_not_allowed_lists_read_and_write(self):
        for path in ("/v1/dispatch/settings", "/operator/api/dispatch/settings"):
            for method in ("POST", "PATCH", "DELETE", "OPTIONS"):
                with self.subTest(path=path, method=method):
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(Request(self.url + path, method=method), timeout=10)
                    with caught.exception as response:
                        self.assertEqual(response.code, 405)
                        self.assertEqual(response.headers["Allow"], "GET, PUT")
                        self.assertEqual(response.read(), b'{"detail":"Method Not Allowed"}')

    def test_capacity_is_owner_controlled_validated_and_persistent(self):
        route = "/v1/dispatch/settings"
        initial = self.get(route, RUNNER)
        self.assertEqual(initial, (200, {"paused": False, "paused_scopes": [],
                                       "max_writers": 10, "active_writers": 0,
                                       "max_building_writers": 5, "building_writers": 0,
                                       "delivering_writers": 0, "building_reservations": [],
                                       "quota_pause_percent": None, "quotas": []}))
        for token, code in ((None, 401), (RUNNER, 403), ("x" * 32, 401)):
            self.assertEqual(self.request(route, token, {"max_writers": 9}, method="PUT")[0], code)
        for field in ("max_writers", "max_building_writers"):
            for value in (0, -1, True, 1.5, "5", None, 2**64):
                with self.subTest(field=field, value=value):
                    self.assertEqual(self.request(route, OWNER, {field: value}, method="PUT")[0], 422)
        self.assertEqual(self.request(route, OWNER, {"max_writers": 4}, method="PUT")[0], 409)
        self.assertEqual(self.request(route, OWNER, {"max_building_writers": 11}, method="PUT")[0], 409)
        self.assertEqual(self.get(route, OWNER), initial)
        self.assertEqual(self.request(route, OWNER, {"max_writers": 3, "max_building_writers": 2},
                                      method="PUT")[0], 200)
        self.assertEqual(self.request(route, OWNER, {"paused": None}, method="PUT")[0], 422)
        self.assertEqual(self.request(route, OWNER, {"aging_seconds": 42}, method="PUT")[0], 422)
        self.assertEqual(self.request(route, OWNER, {"max_writers": 9},
                                      {"Origin": "https://evil.example"}, method="PUT")[0], 403)
        self.assertEqual(self.request(route, OWNER, {"paused": True,
                                                    "max_writers": 7}, method="PUT")[0], 200)
        status, saved = self.request(route, OWNER, {"max_writers": 6}, method="PUT")
        self.assertEqual((status, saved), (200, {"paused": True, "paused_scopes": [],
                                               "max_writers": 6, "active_writers": 0,
                                               "max_building_writers": 2, "building_writers": 0,
                                               "delivering_writers": 0, "building_reservations": [], "quota_pause_percent": None,
                                               "quotas": []}))
        initialize(self.path)
        with connect(self.path, mode="ro") as db:
            row = db.execute("SELECT * FROM dispatch_settings").fetchone()
            self.assertEqual((row["paused"], row["max_writers"]), (1, 6))
        # A fresh server process reads the same saved limit, not a charter or a default.
        self.stop_server(self.server)
        self.start_server(self.path)
        self.assertEqual(self.get(route, OWNER), (200, saved))



    def test_unpinned_intake_has_a_visible_direct_wait_and_is_launchable(self):
        request = {
            "repository_id": "repo", "goal": "Unpinned work", "target": "report",
        }
        receipt_key = {"Idempotency-Key": "direct-authorized-request"}
        self.assertEqual(self.request("/v1/items", RUNNER, request, receipt_key)[0], 403)
        status, item = self.request("/v1/items", OWNER, request, receipt_key)
        self.assertEqual(status, 201)
        row = self.get("/v1/operator/executions?kind=open", OWNER)[1]["items"][0]
        self.assertEqual(row["wait_reason"], "No live active Captain with pickup authority")
        status, captain = self.request("/v1/captains", RUNNER, {
            "session_ref": "captain", "charter_revision": "one",
        })
        self.assertEqual(status, 201)
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}/writer"
        body = {"expected_version": item["execution"]["version"], "captain_id": captain["id"],
                "runtime": "native", "nonce": "n" * 16, "token_digest": "a" * 64}
        self.assertEqual(self.request("/v1/dispatch/settings", RUNNER, {"paused": True}, method="PUT")[0], 403)
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": True}, method="PUT")[0], 200)
        self.assertEqual(self.request(route, RUNNER, body)[0], 409)
        self.request("/v1/dispatch/settings", OWNER, {"paused": False}, method="PUT")
        status, binding = self.request(route, RUNNER, body)
        self.assertEqual(status, 200, binding)
        self.assertEqual(binding["state"]["status"], "running")
        self.assertEqual(self.request("/v1/items", OWNER, request, receipt_key), (201, item))
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work_items").fetchone()[0], 1)

    def captain(self, name, runtime, account=None):
        pickup = {"repositories": {"repo": None}, "runtime": runtime, **({"account": account} if account else {})}
        status, captain = self.request("/v1/captains", RUNNER, {
            "session_ref": name, "charter_revision": "one", "pickup": pickup})
        self.assertEqual(status, 201, captain)
        return captain["id"]

    def item(self):
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Scoped pause work", "target": "report"})
        self.assertEqual(status, 201, item)
        return item

    def register(self, captain, runtime, item, token=None):
        execution = item["execution"]
        return self.request(f"/v1/items/{item['id']}/executions/{execution['id']}/writer", RUNNER, {
            "expected_version": execution["version"], "captain_id": captain, "runtime": runtime,
            "nonce": token_urlsafe(16), "token_digest": digest(token or token_urlsafe(32))})

    def pickup(self, item):
        return self.get(f"/v1/operator/items/{item['id']}", OWNER)[1]["item"]["pickup"]

    def scope(self, field, runtime, account=None, reason=None):
        body = {"runtime": runtime, **({"account": account} if account else {}),
                **({"reason": reason} if reason else {})}
        status, saved = self.request("/v1/dispatch/settings", OWNER, {field: body}, method="PUT")
        self.assertEqual(status, 200, saved)
        return saved

    def test_scoped_pause_validation_and_visibility(self):
        route = "/v1/dispatch/settings"
        pause = {"runtime": "codex", "reason": "Quota exhausted"}
        self.assertEqual(self.request(route, RUNNER, {"pause_scope": pause}, method="PUT")[0], 403)
        for invalid in ({"runtime": "codex"}, {"runtime": " ", "reason": "r"}, {"reason": "r"},
                        {"runtime": "codex", "reason": "r", "extra": 1}, "codex"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request(route, OWNER, {"pause_scope": invalid}, method="PUT")[0], 422)
        self.assertEqual(self.request(route, OWNER, {"pause_scope": pause, "resume_scope": {"runtime": "codex"}},
                                      method="PUT")[0], 422)
        saved = self.scope("pause_scope", "codex", reason="Quota exhausted")
        self.scope("pause_scope", "copilot-app", account="team", reason="Seat limit")
        saved = self.get(route, RUNNER)[1]
        self.assertFalse(saved["paused"])
        self.assertEqual([(row["runtime"], row["account"], row["reason"]) for row in saved["paused_scopes"]],
                         [("codex", "", "Quota exhausted"), ("copilot-app", "team", "Seat limit")])
        self.assertTrue(all(row["paused_at"] for row in saved["paused_scopes"]))
        overview = self.get("/v1/operator/overview", OWNER)[1]["dispatch"]
        self.assertEqual(overview, {"paused": False, "paused_scopes": saved["paused_scopes"]})
        # Re-pausing updates the reason; resuming an unpaused scope is a no-op.
        self.scope("pause_scope", "codex", reason="Billing cap")
        self.scope("resume_scope", "codex", account="other")
        saved = self.scope("resume_scope", "copilot-app", account="team")
        self.assertEqual([(row["runtime"], row["reason"]) for row in saved["paused_scopes"]], [("codex", "Billing cap")])
        saved = self.scope("resume_scope", "codex")
        self.assertEqual(saved["paused_scopes"], [])

    def test_scoped_pause_blocks_only_its_captains_in_both_directions(self):
        codex = self.captain("codex-captain", "codex", "funded")
        app = self.captain("app-captain", "copilot-app")
        first, second, third = self.item(), self.item(), self.item()
        self.assertEqual(sorted(self.pickup(first)["captain_ids"]), sorted([codex, app]))

        self.scope("pause_scope", "codex", reason="Codex quota exhausted")
        decision = self.pickup(first)
        self.assertEqual((decision["eligible"], decision["captain_ids"]), (True, [app]))
        status, refused = self.register(codex, "codex", first)
        self.assertEqual(status, 409)
        self.assertIn("Dispatch is paused for runtime codex: Codex quota exhausted", refused["detail"])
        writer_token = token_urlsafe(32)
        status, running = self.register(app, "copilot-app", first, writer_token)
        self.assertEqual(status, 200, running)

        self.scope("resume_scope", "codex")
        self.scope("pause_scope", "copilot-app", reason="App quota exhausted")
        decision = self.pickup(second)
        self.assertEqual((decision["eligible"], decision["captain_ids"]), (True, [codex]))
        self.assertEqual(self.register(app, "copilot-app", second)[0], 409)
        status, binding = self.register(codex, "codex", second)
        self.assertEqual(status, 200, binding)
        # Pausing the app scope neither ends nor hands off its running writer.
        item = self.get(f"/v1/operator/items/{first['id']}", OWNER)[1]["item"]
        self.assertEqual(item["status"], "running")
        self.assertEqual(item["writer"]["id"], running["writer"]["id"])
        self.assertNotEqual(item["writer"]["state"], "ended")
        status, current = self.request("/v1/writer/progress", writer_token, {"note": "still working"})
        self.assertEqual(status, 200, current)
        self.assertEqual(current["writer"]["attempt_id"], running["writer"]["attempt_id"])

        # An account pause covers only that account of the runtime.
        self.scope("resume_scope", "copilot-app")
        self.scope("pause_scope", "codex", account="other", reason="Other account exhausted")
        self.assertEqual(sorted(self.pickup(third)["captain_ids"]), sorted([codex, app]))
        self.scope("pause_scope", "codex", account="funded", reason="Funded account exhausted")
        self.assertEqual(self.pickup(third)["captain_ids"], [app])

        # When every eligible Captain is paused the item waits visibly.
        self.scope("pause_scope", "copilot-app", reason="App quota exhausted")
        decision = self.pickup(third)
        self.assertEqual((decision["eligible"], decision["code"]), (False, "paused"))
        self.assertIn("runtime codex account funded: Funded account exhausted", decision["reason"])
        self.assertIn("runtime copilot-app: App quota exhausted", decision["reason"])
        row = self.get(f"/v1/operator/items/{third['id']}", OWNER)[1]["item"]
        self.assertEqual(row["wait_reason"], decision["reason"])

    def report_quota(self, captain, snapshot):
        return self.request(f"/v1/captains/{captain}/quota", RUNNER, snapshot, method="PUT")

    def observed(self, remaining, minutes_ago=0):
        return {"provider": "openai-codex", "source": "codex_app_server_account_rate_limits",
                "observed_at": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
                "status": "observed", "buckets": [
                    {"id": "codex.primary", "used_percent": 100 - remaining, "remaining_percent": remaining,
                     "window_minutes": 300, "resets_at": "2027-01-01T00:00:00Z"},
                    {"id": "codex.credits", "unlimited": True}]}

    def unavailable(self, minutes_ago=0):
        return {"provider": "github-copilot", "source": "none", "status": "unavailable",
                "observed_at": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
                "reason": "The Copilot App exposes no supported quota source"}

    def test_normalized_quota_surfaces_server_validation_without_mutating_observations(self):
        codex = self.captain("codex-captain", "codex")
        app = self.captain("app-captain", "copilot-app")
        codex_view = {"rateLimits": {"primary": {"usedPercent": 101}}}
        copilot_view = {"quotaSnapshots": {f"quota{i}": {"remainingPercentage": 50} for i in range(33)}}
        for captain, snapshot, field in (
            (codex, quota.codex_rate_limits(codex_view), ["buckets", 0, "used_percent"]),
            (app, quota.copilot_account_quota(copilot_view), ["buckets"]),
        ):
            with self.subTest(field=field):
                status, body = self.report_quota(captain, snapshot)
                self.assertEqual(status, 422, body)
                self.assertEqual(body["detail"][0]["loc"], ["body", *field])
        self.assertEqual(self.get("/v1/dispatch/settings", RUNNER)[1]["quotas"], [])

    def test_quota_reports_are_validated_scoped_and_shown_with_freshness(self):
        plain = self.request("/v1/captains", RUNNER, {"session_ref": "plain", "charter_revision": "one"})[1]["id"]
        status, refused = self.report_quota(plain, self.observed(50))
        self.assertEqual(status, 409, refused)
        self.assertIn("no runtime dispatch scope", refused["detail"])
        self.assertEqual(self.report_quota("missing-captain", self.observed(50))[0], 404)
        codex = self.captain("codex-captain", "codex", "funded")
        app = self.captain("app-captain", "copilot-app")
        good = self.observed(50)
        invalid = [
            {**good, "buckets": []},
            {**good, "status": "estimated"},
            {**good, "extra": 1},
            {**good, "observed_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
            {**good, "buckets": [{"id": "codex.primary", "remaining_percent": 101}]},
            {**good, "buckets": [{"id": "codex.primary", "unlimited": True, "remaining_percent": 5}]},
            {**good, "buckets": [{"id": "codex.primary", "tokens_left": 5}]},
            {**good, "source": "none"},
            {**good, "source": "manual_estimate"},
            {**good, "provider": "github-copilot"},
            {**good, "buckets": [{"id": "codex.primary", "used_percent": 40, "remaining_percent": 70}]},
            {**self.unavailable(), "buckets": [{"id": "guess", "remaining_percent": 50}]},
            {key: value for key, value in self.unavailable().items() if key != "reason"},
        ]
        for body in invalid:
            with self.subTest(body=body):
                self.assertEqual(self.report_quota(codex, body)[0], 422)
        status, saved = self.report_quota(app, self.unavailable(minutes_ago=120))
        self.assertEqual(status, 200, saved)
        self.assertEqual((saved["runtime"], saved["account"], saved["captain_id"]), ("copilot-app", "", app))
        self.assertEqual(self.report_quota(codex, self.observed(50))[0], 200)
        settings = self.get("/v1/dispatch/settings", RUNNER)[1]
        self.assertIsNone(settings["quota_pause_percent"])
        quotas = {row["runtime"]: row for row in settings["quotas"]}
        self.assertEqual(quotas["codex"]["account"], "funded")
        self.assertEqual([bucket["remaining_percent"] for bucket in quotas["codex"]["snapshot"]["buckets"]], [50, None])
        self.assertLess(quotas["codex"]["age_seconds"], 60)
        self.assertFalse(quotas["codex"]["stale"])
        unavailable = quotas["copilot-app"]
        self.assertEqual((unavailable["snapshot"]["status"], unavailable["snapshot"]["buckets"]), ("unavailable", []))
        self.assertGreaterEqual(unavailable["age_seconds"], 7200)
        self.assertTrue(unavailable["stale"])
        # With the threshold off by default, even exhausted quota never pauses dispatch.
        self.assertEqual(self.report_quota(codex, self.observed(0))[0], 200)
        self.assertEqual(self.get("/v1/dispatch/settings", RUNNER)[1]["paused_scopes"], [])
        muster = self.get("/v1/muster/status", RUNNER)[1]
        self.assertEqual(sorted(row["runtime"] for row in muster["dispatch_quotas"]), ["codex", "copilot-app"])

    def test_quota_threshold_pauses_and_lifts_only_its_own_scope(self):
        route = "/v1/dispatch/settings"
        codex = self.captain("codex-captain", "codex", "funded")
        app = self.captain("app-captain", "copilot-app")
        item = self.item()
        self.assertEqual(self.request(route, RUNNER, {"quota_pause_percent": 10}, method="PUT")[0], 403)
        for value in (-1, 100, 1.5, True, "5", None):
            with self.subTest(value=value):
                self.assertEqual(self.request(route, OWNER, {"quota_pause_percent": value}, method="PUT")[0], 422)
        status, saved = self.request(route, OWNER, {"quota_pause_percent": 10}, method="PUT")
        self.assertEqual((status, saved["quota_pause_percent"]), (200, 10))

        self.assertEqual(self.report_quota(codex, self.observed(50, minutes_ago=10))[0], 200)
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], [])
        status, low = self.report_quota(codex, self.observed(8, minutes_ago=8))
        self.assertEqual(status, 200, low)
        pauses = self.get(route, RUNNER)[1]["paused_scopes"]
        self.assertEqual([(row["runtime"], row["account"]) for row in pauses], [("codex", "funded")])
        self.assertIn("Quota: codex.primary has 8% remaining, at or below the owner threshold of 10%", pauses[0]["reason"])
        self.assertEqual(low["applied_pause"], pauses[0]["reason"])
        self.assertEqual(self.pickup(item)["captain_ids"], [app])
        status, refused = self.register(codex, "codex", item)
        self.assertEqual(status, 409)
        self.assertIn("Quota: codex.primary", refused["detail"])

        # Incomplete observations never lift a quota pause.
        incomplete = self.observed(90, minutes_ago=8)
        incomplete["buckets"].append({"id": "codex.secondary", "window_minutes": 10080})
        status, kept = self.report_quota(codex, incomplete)
        self.assertEqual((status, kept["applied_pause"]), (200, pauses[0]["reason"]))
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], pauses)

        # Older observations are refused; unavailable ones never pause or resume.
        self.assertEqual(self.report_quota(codex, self.observed(90, minutes_ago=9))[0], 409)
        self.assertEqual(self.report_quota(codex, {**self.unavailable(minutes_ago=7), "provider": "openai-codex"})[0], 200)
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], pauses)
        self.assertEqual(self.report_quota(app, self.unavailable(minutes_ago=7))[0], 200)
        self.assertEqual(self.pickup(item)["captain_ids"], [app])

        status, recovered = self.report_quota(codex, self.observed(60, minutes_ago=6))
        self.assertEqual((status, recovered["applied_pause"]), (200, None))
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], [])
        self.assertEqual(sorted(self.pickup(item)["captain_ids"]), sorted([codex, app]))
        # A stale observation is recorded for display but never pauses.
        stale_captain = self.captain("stale-captain", "codex", "stale")
        status, stale = self.report_quota(stale_captain, self.observed(1, minutes_ago=90))
        self.assertEqual((status, stale["stale"], stale["applied_pause"]), (200, True, None))
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], [])
        self.assertIn(stale_captain, self.pickup(item)["captain_ids"])
        ended = self.request(f"/v1/captains/{stale_captain}", RUNNER, {
            "charter_revision": "one", "wake_count": 0, "state": "ended", "focus": [], "sessions": []}, method="PUT")
        self.assertEqual(ended[0], 200, ended[1])
        self.assertEqual(sorted(self.pickup(item)["captain_ids"]), sorted([codex, app]))

        # An owner pause is never lifted or rewritten by quota monitoring.
        self.scope("pause_scope", "codex", account="funded", reason="Billing cap")
        for remaining, minutes in ((5, 5), (90, 4)):
            status, report = self.report_quota(codex, self.observed(remaining, minutes_ago=minutes))
            self.assertEqual((status, report["applied_pause"]), (200, None))
            self.assertEqual([row["reason"] for row in self.get(route, RUNNER)[1]["paused_scopes"]], ["Billing cap"])
        self.scope("resume_scope", "codex", account="funded")

        # Turning the threshold off lifts a quota pause on the next fresh observation.
        self.assertEqual(self.report_quota(codex, self.observed(5, minutes_ago=3))[0], 200)
        self.assertEqual(len(self.get(route, RUNNER)[1]["paused_scopes"]), 1)
        status, saved = self.request(route, OWNER, {"quota_pause_percent": 0}, method="PUT")
        self.assertEqual((status, saved["quota_pause_percent"]), (200, None))
        self.assertEqual(self.report_quota(codex, self.observed(5, minutes_ago=2))[0], 200)
        self.assertEqual(self.get(route, RUNNER)[1]["paused_scopes"], [])

    def test_global_pause_still_blocks_every_scope(self):
        codex = self.captain("codex-captain", "codex")
        app = self.captain("app-captain", "copilot-app")
        item = self.item()
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": True}, method="PUT")[0], 200)
        decision = self.pickup(item)
        self.assertEqual((decision["eligible"], decision["code"], decision["reason"]),
                         (False, "paused", "Dispatch is paused"))
        for captain, runtime in ((codex, "codex"), (app, "copilot-app")):
            status, refused = self.register(captain, runtime, item)
            self.assertEqual(status, 409)
            self.assertIn("Dispatch is paused. No new writers", refused["detail"])
        self.assertEqual(self.request("/v1/dispatch/settings", OWNER, {"paused": False}, method="PUT")[0], 200)
        self.assertEqual(self.register(app, "copilot-app", item)[0], 200)

    def test_concurrent_captains_claim_once_and_paused_scope_never_wins(self):
        codex = self.captain("codex-captain", "codex")
        app = self.captain("app-captain", "copilot-app")
        self.scope("pause_scope", "codex", reason="Codex quota exhausted")
        for _ in range(3):
            item = self.item()
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda pair: self.register(pair[0], pair[1], item),
                                        [(codex, "codex"), (app, "copilot-app")]))
            codes = [status for status, _ in results]
            self.assertEqual(codes, [409, 200], results)
            self.assertEqual(results[1][1]["writer"]["captain_id"], app)
        self.scope("resume_scope", "codex")
        item = self.item()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pair: self.register(pair[0], pair[1], item),
                                    [(codex, "codex"), (app, "copilot-app")]))
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
