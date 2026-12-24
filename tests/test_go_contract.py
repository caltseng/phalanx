"""Retained production HTTP vectors from the independent Python retirement audit."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from phalanx.transitions import item_branch
from fixtures import OWNER, RUNNER, ServerFixture


class RetirementContractTest(ServerFixture, unittest.TestCase):
    def test_completed_deployment_retirement_after_window_and_renamed_check(self):
        for configured, readable in ((None, False), ("Replacement", True), ("Deploy", True)):
            with self.subTest(configured=configured), TemporaryDirectory() as temporary:
                path = Path(temporary) / "fixture.sqlite3"
                settings = {"PHALANX_READABLE_ITEM_BRANCHES": "1"} if readable else {}
                server = self.start_server(path, **settings)
                try:
                    self.assertEqual(self.request("/v1/repositories", OWNER, {
                        "id": "fixture", "remote": "https://github.com/example/fixture.git",
                    })[0], 200)
                    code, item = self.request("/v1/items", OWNER, {
                        "repository_id": "fixture", "goal": "Retained / G3 .. CONTRACT!", "label": "branch-rollout",
                    }, {"Idempotency-Key": "g3-contract"})
                    self.assertEqual(code, 201)
                    branch = item_branch(item["id"])
                    if readable:
                        self.assertRegex(branch, r"^phalanx/retained-g3-contract-[0-9a-f]{12}$")
                    else:
                        self.assertRegex(item["id"], r"^[0-9a-f]{32}$")
                        # A pre-upgrade consumer only knows the full-hash format.
                        branch = "phalanx/" + hashlib.sha256(item["id"].encode()).hexdigest()
                    execution = item["execution"]
                    item_route = f"/v1/items/{item['id']}"
                    execution_route = f"{item_route}/executions/{execution['id']}"
                    code, edited = self.request(execution_route, OWNER, {
                        "expected_version": execution["version"], "goal": "Edited goal",
                    }, method="PATCH")
                    self.assertEqual(code, 200, edited)
                    code, current = self.get(item_route, OWNER)
                    self.assertEqual(code, 200, current)
                    self.assertEqual(item_branch(current["id"]), branch)
                    merged_at = datetime.now(UTC) - timedelta(days=2)
                    old = merged_at.isoformat()
                    head, base, merge = "a" * 40, "b" * 40, "c" * 40
                    route = f"{execution_route}/github-observation"
                    observation = {
                        "observed_at": (merged_at - timedelta(minutes=1)).isoformat(), "target_base": "main",
                        "pr": {"number": 1, "state": "open", "merged": False, "draft": False,
                               "head_ref": branch, "head_sha": head, "base_ref": "main", "base_sha": base},
                    }
                    other_branch = ("phalanx/" + hashlib.sha256(item["id"].encode()).hexdigest()
                                    if readable else "phalanx/not-the-item-branch")
                    code, response = self.request(route, RUNNER, dict(
                        observation, pr=dict(observation["pr"], head_ref=other_branch)))
                    self.assertEqual(code, 409, response)
                    code, response = self.request(route, RUNNER, observation)
                    self.assertEqual(code, 200, response)
                    if readable:
                        self.assert_board_paginates_both_item_formats(item["id"])
                    url = "https://github.com/example/fixture/pull/1"
                    state = dict(execution["state"], stage="delivery", status="waiting_for_external",
                                 candidate=head, primary_pr=url,
                                 wait={"reason": "Fixture delivery", "trigger": "observation"})
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE executions SET state_json=? WHERE id=?",
                                   (json.dumps(state), execution["id"]))
                        db.commit()
                    code, response = self.request(route, RUNNER, {
                        "observed_at": old, "target_base": "main",
                        "pr": {"number": 1, "state": "closed", "merged": True, "draft": False,
                               "head_ref": branch, "head_sha": head,
                               "base_ref": "main", "base_sha": base, "merge_commit": merge,
                               "merged_at": old},
                        "deployment": {"commit": merge, "check_name": "Deploy", "state": "pending"},
                    })
                    self.assertEqual(code, 200, response)
                    with closing(sqlite3.connect(path)) as db:
                        db.execute("UPDATE executions SET updated_at=? WHERE id=?", (old, execution["id"]))
                        db.commit()
                        persisted, = db.execute("SELECT state_json FROM executions WHERE id=?",
                                                (execution["id"],)).fetchone()
                    self.assertEqual(json.loads(persisted)["status"], "completed")
                    before = self.durable(path)
                    heartbeat = {"deployment_checks": {"fixture": configured}}
                    for _ in range(2):
                        code, response = self.request("/v1/reconcilers/contract/heartbeat", RUNNER, heartbeat)
                        self.assertEqual(code, 200, response)
                        after = self.durable(path)
                        for table in before:
                            if table not in ("github_observations", "reconciler_heartbeats", "operator_change"):
                                self.assertEqual(before[table], after[table], table)
                        with closing(sqlite3.connect(path)) as db:
                            latest, = db.execute(
                                "SELECT observation_json FROM github_observations "
                                "ORDER BY last_observed_at DESC,observed_at DESC LIMIT 1").fetchone()
                            heartbeat_count, = db.execute(
                                "SELECT count(*) FROM reconciler_heartbeats WHERE runner_id='contract'").fetchone()
                        self.assertEqual(heartbeat_count, 1)
                        self.assertEqual(json.loads(latest)["deployment"]["state"],
                                         "pending" if configured == "Deploy" else "disabled")
                        if configured != "Deploy":
                            code, flags = self.get("/v1/flags", OWNER)
                            self.assertEqual(code, 200)
                            self.assertFalse([flag for flag in flags["flags"]
                                              if flag["execution_id"] == execution["id"]])
                        before = after
                finally:
                    self.stop_server(server)

    def assert_board_paginates_both_item_formats(self, readable_id):
        code, legacy = self.request("/v1/items", OWNER, {
            "repository_id": "fixture", "goal": "Legacy-format report", "target": "report",
            "label": "branch-rollout",
        }, {"Idempotency-Key": "legacy-format-report"})
        self.assertEqual(code, 201, legacy)
        self.assertRegex(legacy["id"], r"^[0-9a-f]{32}$")
        code, listing = self.get("/v1/operator/executions", OWNER)
        self.assertEqual(code, 200, listing)
        self.assertEqual({row["item_id"] for row in listing["items"]}, {readable_id, legacy["id"]})
        for item_id in (readable_id, legacy["id"]):
            code, detail = self.get(f"/v1/operator/items/{item_id}", OWNER)
            self.assertEqual(code, 200, detail)
            self.assertEqual(detail["item"]["item_id"], item_id)
        group = "/v1/operator/groups/branch-rollout?limit=1"
        code, first = self.get(group, OWNER)
        self.assertEqual(code, 200, first)
        self.assertEqual([row["item_id"] for row in first["items"]], [readable_id])
        code, second = self.get(f"{group}&cursor={first['next_cursor']}", OWNER)
        self.assertEqual(code, 200, second)
        self.assertEqual([row["item_id"] for row in second["items"]], [legacy["id"]])
        self.assertIsNone(second["next_cursor"])

    @staticmethod
    def durable(path):
        with closing(sqlite3.connect(path)) as db:
            names = [name for name, in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: sorted(db.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall(), key=repr)
                    for name in names}
