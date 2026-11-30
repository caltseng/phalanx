from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_bootstrap import OWNER, RUNNER, ServerFixture, claim_stage


class DependencyDispatchTests(ServerFixture, unittest.TestCase):
    def test_owner_steering_is_versioned_and_rejects_active_changes(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "queue.sqlite3")
        for repository in ("source", "consumer"):
            self.assertEqual(self.request("/v1/repositories", OWNER, {
                "id": repository, "remote": f"https://example.com/{repository}.git"})[0], 200)
        status, source = self.request("/v1/items", OWNER, {
            "repository_id": "source", "goal": "Review this repository", "target": "report"})
        self.assertEqual(status, 201, source)
        status, consumer = self.request("/v1/items", OWNER, {
            "goal": "Review this repository", "repository_id": "consumer", "target": "report",
            "dependencies": [{"upstream_id": source["id"], "milestone": "report"}],
        })
        self.assertEqual(status, 201, consumer)
        self.assertEqual(consumer["execution"]["unmet_dependencies"][0]["upstream_id"], source["id"])
        execution = consumer["execution"]
        path = f"/v1/items/{consumer['id']}/executions/{execution['id']}"

        def steer(token, version):
            return self.request(path, token, {"expected_version": version, "goal": "New goal",
                                              "dependencies": []}, method="PATCH")

        self.assertEqual(steer(RUNNER, execution["version"])[0], 403)
        status, changed = steer(OWNER, execution["version"])
        self.assertEqual(status, 200, changed)
        self.assertEqual(changed["execution"]["unmet_dependencies"], [])
        self.assertEqual(steer(OWNER, execution["version"])[0], 409)
        claimed = claim_stage(self, consumer["id"], "w" * 32)
        self.assertEqual(claimed["request"]["goal"], "New goal")
        self.assertEqual(steer(OWNER, claimed["execution"]["version"])[0], 409)
        status, history = self.get(path + "/timeline", OWNER)
        self.assertEqual(status, 200, history)
        self.assertEqual(history[-2]["details"]["before"]["dependencies"][0]["upstream_id"], source["id"])
