"""Direct dispatch settings and visible intake."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fixtures import (
    OWNER, RUNNER, SharedServerFixture, connect, digest, initialize, write_transaction)


class DispatchTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.request("/v1/repositories", OWNER, {"id": "repo", "remote": "https://github.com/e/r.git"})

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
                                       "delivering_writers": 0}))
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
                                               "delivering_writers": 0}))
        initialize(self.path)
        with connect(self.path, mode="ro") as db:
            row = db.execute("SELECT * FROM dispatch_settings").fetchone()
            self.assertEqual((row["paused"], row["max_writers"]), (1, 6))
        # A fresh server process reads the same saved limit, not a charter or a default.
        self.stop_server(self.server)
        self.start_server(self.path)
        self.assertEqual(self.get(route, OWNER), (200, saved))



    def test_unpinned_intake_has_a_visible_direct_wait_and_is_launchable(self):
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Unpinned work", "target": "report",
        })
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
