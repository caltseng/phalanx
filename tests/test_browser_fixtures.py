import base64
import unittest
from unittest.mock import patch

import browser_fixtures
from browser_fixtures import ORIGIN, FixturePage, read_fixture


class FixturePageTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        patcher = patch.multiple(browser_fixtures.Socket, __init__=lambda page, url: setattr(page, "next_id", 0),
                                 send=lambda page, payload: self.sent.append(payload),
                                 receive=lambda page: self.replies.pop(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.replies = [{"id": 1, "result": {}}, {"id": 2, "result": {}}]
        self.page = FixturePage("ws://unused")

    def paused(self, path):
        return {"method": "Fetch.requestPaused",
                "params": {"requestId": path, "request": {"url": ORIGIN + path}}}

    def test_every_fixture_request_is_intercepted(self):
        self.assertEqual([(call["method"], call["params"]) for call in self.sent],
                         [("Network.enable", {}), ("Fetch.enable", {"patterns": [{"urlPattern": ORIGIN + "/*"}]})])

    def test_requests_arriving_during_a_call_are_answered_from_the_repository(self):
        self.sent.clear()
        # A late error for an answered request whose page has gone must not end the call.
        self.replies = [self.paused("/server/assets/operator-rows.js?v=1"), {"id": 4, "error": {"code": -32602}},
                        {"id": 3, "result": {"value": "PASS"}}]
        self.assertEqual(self.page.call("Runtime.evaluate"), {"value": "PASS"})
        answer = self.sent[1]
        self.assertEqual((answer["method"], answer["params"]["responseCode"]), ("Fetch.fulfillRequest", 200))
        self.assertEqual(base64.b64decode(answer["params"]["body"]),
                         (browser_fixtures.ROOT / "server/assets/operator-rows.js").read_bytes())

    def test_failed_loads_are_recorded_but_cancelled_ones_are_not(self):
        for canceled in (True, False):
            self.page.on_event({"method": "Network.loadingFailed", "params": {
                "type": "Script", "errorText": "net::ERR_NO_BUFFER_SPACE", "canceled": canceled}})
        self.assertEqual(self.page.failed, ["Script net::ERR_NO_BUFFER_SPACE"])

    def test_only_repository_files_are_served(self):
        for path in ("/operator/?q=%2399", "/tests", "/tests/missing.js", "/../outside", "/%2e%2e/outside", "//host/x"):
            with self.subTest(path=path):
                self.assertEqual(read_fixture(ORIGIN + path)[0], 404)
        self.assertEqual(read_fixture(ORIGIN + "/tests/operator-routes-fixture.html?child")[:2], (200, "text/html"))


if __name__ == "__main__":
    unittest.main()
