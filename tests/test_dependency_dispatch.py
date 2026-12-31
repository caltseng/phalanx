from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fixtures import OWNER, RUNNER, ServerFixture, claim_stage


class DependencyDispatchTests(ServerFixture, unittest.TestCase):
    def dependency_fixture(self):
        directory = self.enterContext(TemporaryDirectory())
        db = Path(directory) / "queue.sqlite3"
        self.start_server(db)
        status, body = self.request("/v1/repositories", OWNER, {
            "id": "source", "remote": "https://example.com/source.git"})
        self.assertEqual(status, 200, body)
        return db

    def add_report_item(self, goal, *parents):
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "source", "goal": goal, "target": "report",
            "dependencies": [{"upstream_id": parent["id"], "milestone": "report"} for parent in parents]})
        self.assertEqual(status, 201, item)
        return item

    def execution_path(self, item):
        return f"/v1/items/{item['id']}/executions/{item['execution']['id']}"

    def cancel_item(self, item, **disposition):
        return self.request(self.execution_path(item) + "/cancel", OWNER, {
            "expected_version": item["execution"]["version"], "reason": "Withdraw work", **disposition})

    def read_item(self, item):
        status, body = self.get(f"/v1/items/{item['id']}", OWNER)
        self.assertEqual(status, 200, body)
        return body

    def test_cancellation_rejects_missing_disposition_then_drops_only_affected_edges(self):
        self.dependency_fixture()
        root = self.add_report_item("Root")
        other = self.add_report_item("Other")
        first = self.add_report_item("First", root, other)
        second = self.add_report_item("Second", root)

        status, error = self.cancel_item(root)
        self.assertEqual(status, 409, error)
        for dependent in (first, second):
            self.assertIn(dependent["id"], str(error))
        self.assertEqual(self.read_item(root)["execution"]["version"], root["execution"]["version"])
        self.assertEqual(self.read_item(first)["execution"]["version"], first["execution"]["version"])

        status, result = self.cancel_item(root, drop_dependent_edges=True)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"]["status"], "cancelled")
        self.assertEqual([edge["upstream_id"] for edge in
                          self.read_item(first)["execution"]["unmet_dependencies"]], [other["id"]])
        self.assertEqual(self.read_item(second)["execution"]["unmet_dependencies"], [])

    def test_cancel_supersession_rejects_stranded_replacement_and_preserves_milestone(self):
        self.dependency_fixture()
        root = self.add_report_item("Root")
        dependent = self.add_report_item("Dependent", root)
        invalid = self.add_report_item("Cancelled replacement")
        self.assertEqual(self.cancel_item(invalid)[0], 200)

        status, error = self.cancel_item(root, superseded_by=[invalid["id"]])
        self.assertEqual(status, 409, error)
        self.assertEqual(self.read_item(root)["execution"]["state"]["status"], "queued")
        self.assertEqual(self.read_item(dependent)["execution"]["unmet_dependencies"][0]["upstream_id"], root["id"])

        replacement = self.add_report_item("Replacement")
        status, result = self.cancel_item(root, superseded_by=[replacement["id"]])
        self.assertEqual(status, 200, result)
        edge, = self.read_item(dependent)["execution"]["unmet_dependencies"]
        self.assertEqual((edge["upstream_id"], edge["milestone"]), (replacement["id"], "report"))

    def test_cancel_cascades_through_shared_dependents(self):
        self.dependency_fixture()
        root = self.add_report_item("Root")
        middle = self.add_report_item("Middle", root)
        last = self.add_report_item("Last", root, middle)
        unrelated = self.add_report_item("Unrelated")

        status, result = self.cancel_item(root, cascade_cancel=True)
        self.assertEqual(status, 200, result)
        for item in (root, middle, last):
            state = self.read_item(item)["execution"]["state"]
            self.assertTrue(state["status"] == "cancelled" or state["pending_output"] == "cancelled", state)
        self.assertEqual(self.read_item(unrelated)["execution"]["state"]["status"], "queued")

    def test_cancel_supersession_does_not_retarget_active_dependent(self):
        db = self.dependency_fixture()
        root = self.add_report_item("Rerun prerequisite")
        dependent = self.add_report_item("Already active dependent", root)
        replacement = self.add_report_item("Replacement")
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE executions SET state_json=json_set(state_json, '$.status', 'running') WHERE id=?",
                               (dependent["execution"]["id"],))

        status, error = self.cancel_item(root, superseded_by=[replacement["id"]])
        self.assertEqual(status, 409, error)
        self.assertIn(dependent["id"], str(error))
        self.assertEqual(self.read_item(root)["execution"]["version"], root["execution"]["version"])
        self.assertEqual(self.read_item(dependent)["execution"]["unmet_dependencies"][0]["upstream_id"], root["id"])

    def test_cascade_preserves_pending_completion_and_continues_through_it(self):
        db = self.dependency_fixture()
        root = self.add_report_item("Rerun prerequisite")
        middle = self.add_report_item("Finalizing report", root)
        last = self.add_report_item("Downstream report", middle)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE executions SET state_json=json_set(state_json, '$.pending_output', 'completed') WHERE id=?",
                               (middle["execution"]["id"],))

        status, result = self.cancel_item(root, cascade_cancel=True)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"]["status"], "cancelled")
        finalizing = self.read_item(middle)["execution"]
        self.assertEqual(finalizing["state"]["pending_output"], "completed")
        self.assertEqual(finalizing["version"], middle["execution"]["version"])
        downstream = self.read_item(last)["execution"]["state"]
        self.assertTrue(downstream["status"] == "cancelled" or downstream["pending_output"] == "cancelled", downstream)
        status, page = self.get("/v1/operator/executions?kind=open", OWNER)
        self.assertEqual(status, 200, page)
        row = next(row for row in page["items"] if row["item_id"] == middle["id"])
        self.assertNotIn("stranded_dependencies", row)

    def test_stranded_dependency_action_only_blocks_queued_work(self):
        db = self.dependency_fixture()
        root = self.add_report_item("Rerun prerequisite")
        running = self.add_report_item("Attempt with pinned inputs", root)
        queued = self.add_report_item("Waiting for new inputs", root)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE executions SET state_json=json_set(state_json, '$.status', 'running') WHERE id=?",
                               (running["execution"]["id"],))
        status, body = self.request(self.execution_path(root) + "/close-failure", OWNER, {
            "expected_version": root["execution"]["version"], "reason": "Rerun failed"})
        self.assertEqual(status, 200, body)

        status, page = self.get("/v1/operator/executions?kind=open", OWNER)
        self.assertEqual(status, 200, page)
        rows = {row["item_id"]: row for row in page["items"]}
        self.assertNotIn("stranded_dependencies", rows[running["id"]])
        edge, = rows[queued["id"]]["stranded_dependencies"]
        self.assertEqual(edge["upstream_id"], root["id"])

    def test_drop_does_not_overwrite_a_dependents_in_flight_stop_intent(self):
        db = self.dependency_fixture()
        root = self.add_report_item("Rerun prerequisite")
        dependent = self.add_report_item("Already active dependent", root)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE executions SET state_json=json_set(state_json, '$.status', 'running') WHERE id=?",
                               (dependent["execution"]["id"],))
        status, stopped = self.cancel_item(dependent)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"]["stopping"], "cancelled")

        status, error = self.cancel_item(root, drop_dependent_edges=True)
        self.assertEqual(status, 409, error)
        self.assertIn(dependent["id"], str(error))
        self.assertEqual(self.read_item(root)["execution"]["version"], root["execution"]["version"])
        self.assertEqual(self.cancel_item(root, cascade_cancel=True)[0], 200)
        status, history = self.get(self.execution_path(dependent) + "/timeline", OWNER)
        self.assertEqual(status, 200, history)
        self.assertEqual((history[-1]["event"], history[-1]["details"]["reason"]), ("cancel", "Withdraw work"))

    def test_cancel_supersession_rejects_unmet_draft_only_pr_replacement(self):
        self.dependency_fixture()

        def pr_item(goal, mode):
            status, item = self.request("/v1/items", OWNER, {
                "repository_id": "source", "goal": goal, "target": "checked_in", "publication_mode": mode})
            self.assertEqual(status, 201, item)
            return item

        root = pr_item("Ready prerequisite", "ready")
        draft = pr_item("Draft-only replacement", "draft")
        status, dependent = self.request("/v1/items", OWNER, {
            "repository_id": "source", "goal": "Dependent", "target": "report",
            "dependencies": [{"upstream_id": root["id"], "milestone": "checked_in"}]})
        self.assertEqual(status, 201, dependent)

        status, error = self.cancel_item(root, superseded_by=[draft["id"]])
        self.assertEqual(status, 409, error)
        self.assertIn("Draft-only replacement", str(error))
        self.assertEqual(self.read_item(root)["execution"]["version"], root["execution"]["version"])
        self.assertEqual(self.read_item(dependent)["execution"]["unmet_dependencies"][0]["upstream_id"], root["id"])

    def test_open_operator_work_exposes_and_clears_existing_stranded_edge(self):
        self.dependency_fixture()
        root = self.add_report_item("Root")
        self.assertEqual(self.cancel_item(root)[0], 200)
        dependent = self.add_report_item("Dependent", root)

        def open_dependent():
            status, page = self.get("/v1/operator/executions?kind=open", OWNER)
            self.assertEqual(status, 200, page)
            return next(row for row in page["items"] if row["item_id"] == dependent["id"])

        edge, = open_dependent()["stranded_dependencies"]
        self.assertEqual((edge["upstream_id"], edge["milestone"]), (root["id"], "report"))
        self.assertIn("cancelled", edge["reason"])
        status, result = self.request(self.execution_path(dependent), OWNER, {
            "expected_version": dependent["execution"]["version"], "dependencies": []}, method="PATCH")
        self.assertEqual(status, 200, result)
        self.assertNotIn("stranded_dependencies", open_dependent())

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
