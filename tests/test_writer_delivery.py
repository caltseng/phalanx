from argparse import ArgumentParser, Namespace
from datetime import UTC, datetime, timedelta
import json
import unittest
from unittest.mock import patch

from phalanx import shift, shift_cli, work_cli
from phalanx.api_client import APIError
from phalanx.charter import ShiftError
from phalanx.transitions import item_branch

from fixtures import OWNER, RUNNER, connect, write_transaction
from writer_fixtures import BASE, HEAD, MERGE, OTHER, PR_URL, WriterBase


class WriterDeliverySteeringTest(WriterBase, unittest.TestCase):
    def work(self, token, *arguments):
        parser = ArgumentParser()
        work_cli.configure_work_parser(parser)
        with patch.object(work_cli, "credential", return_value=(self.url, token)), patch("builtins.print") as output:
            work_cli.run_work(parser.parse_args(arguments))
        return json.loads(output.call_args.args[0])

    def checked_in_delivery(self, *, required, **fields):
        item, execution = self.pr_item("checked_in", **fields)
        binding, token, _ = self.register(item, execution, **(
            {"independent_review_charter_revision": "e" * 64} if required else {}))
        binding = self.submit(token, binding, candidate=HEAD)
        binding = self.submit(token, binding, reviewed_candidate=HEAD)
        return self.submit(token, binding, pr_url=PR_URL), token

    def record_review(self, token, head=HEAD, verdict="APPROVE", source="Review result 1",
                      reviewer="independent-agent-run-1"):
        return self.work(token, "review", "--pr", PR_URL, "--head", head, "--reviewer-type", "agent",
                         "--reviewer-id", reviewer, "--independent", "--verdict", verdict,
                         "--scope", "Final diff against main", "--source", source)

    def test_pre_merge_requires_current_recorded_independent_approval(self):
        binding, token = self.checked_in_delivery(
            required=True, acceptance_criteria=["owner review only / no auto-merge"])
        self.assertTrue(binding["independent_final_head_review"])
        command = ("pre-merge", "--pr", PR_URL, "--head")
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(token, *command, HEAD)
        self.ok("/v1/writer/review", token, {
            "expected_version": binding["version"], "pr_url": PR_URL, "head": HEAD,
            "reviewer_type": "agent", "reviewer_id": binding["writer"]["id"], "independent": True,
            "verdict": "APPROVE", "scope": "Final diff", "source": "writer's own transcript",
        }, 409)
        approval = self.record_review(token)
        self.assertTrue(self.work(token, *command, HEAD)["passed"])
        with self.assertRaisesRegex(APIError, "not auto-merge"):
            self.work(token, *command, HEAD, "--auto")
        self.record_review(token, verdict="CHANGES_REQUIRED", source="Review result 2")
        self.assertEqual(self.record_review(token), approval)
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(token, *command, HEAD)
        with self.assertRaisesRegex(APIError, "already recorded with different evidence"):
            self.record_review(token, source="Review result 2")
        self.record_review(token, source="Review result 3")
        self.assertTrue(self.work(token, *command, HEAD)["passed"])

        self.capacity(token, "building")
        self.capacity(token, "delivering", OTHER)
        with self.assertRaisesRegex(APIError, "publication handoff"):
            self.work(token, *command, HEAD)
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(token, *command, OTHER)
        self.record_review(token, OTHER)
        self.assertTrue(self.work(token, *command, OTHER)["passed"])

    def test_writer_status_projects_only_own_check_in_dependency_receipts(self):
        for reviewed_head, merged_head in ((HEAD, HEAD), (None, HEAD), (HEAD, OTHER)):
            with self.subTest(reviewed_head=reviewed_head, merged_head=merged_head):
                upstream, token = self.checked_in_delivery(required=False)
                if reviewed_head is not None:
                    self.record_review(token, reviewed_head, verdict="CHANGES_REQUIRED")
                    self.record_review(token, reviewed_head, source="Review result 2", reviewer="final-reviewer")
                unrelated, unrelated_execution = self.item()
                _, unrelated_token, _ = self.register(unrelated, unrelated_execution)
                downstream, downstream_execution = self.pr_item("report", dependencies=[
                    {"upstream_id": upstream["item_id"], "milestone": "checked_in"},
                ])
                _, downstream_token, _ = self.register(downstream, downstream_execution)
                receipt = {"upstream_id": upstream["item_id"], "pr_url": PR_URL,
                           "merged_head": None, "merge_commit": None, "independent_review": None,
                           "verified": False}
                self.assertEqual(self.work(downstream_token, "status")["check_in_receipts"], [receipt])

                if merged_head != HEAD:
                    self.capacity(token, "building")
                    self.capacity(token, "delivering", merged_head)
                self.observe(upstream, state="closed", merged=True, head_sha=merged_head, merge_commit=MERGE,
                             merged_at=datetime.now(UTC).isoformat(), merge_method="squash_or_rebase")
                receipt.update(merged_head=merged_head, merge_commit=MERGE)
                if reviewed_head == merged_head:
                    receipt.update(independent_review={"verdict": "APPROVE", "reviewer_type": "agent",
                                                       "reviewer_id": "final-reviewer"}, verified=True)
                self.assertEqual(self.work(downstream_token, "status")["check_in_receipts"], [receipt])
                self.assertEqual(self.work(unrelated_token, "status")["check_in_receipts"], [])
                self.ok(f"/v1/items/{upstream['item_id']}/executions/{upstream['id']}/timeline",
                        downstream_token, code=403)
                self.withdraw_binding(self.ok("/v1/writer", unrelated_token))
                self.withdraw_binding(self.ok("/v1/writer", downstream_token))

    def test_replacement_writer_cannot_record_the_previous_writers_approval(self):
        binding, _ = self.checked_in_delivery(required=True)
        previous = binding["writer"]["id"]
        _, replacement, _ = self.register(binding["item_id"], binding["id"], replaces=previous, replaced_stopped=True)
        with self.assertRaisesRegex(APIError, "former writer"):
            self.record_review(replacement, reviewer=previous)
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(replacement, "pre-merge", "--pr", PR_URL, "--head", HEAD)

    def test_pre_merge_can_declare_a_requirement_without_captain_projection(self):
        binding, token = self.checked_in_delivery(required=False)
        self.assertFalse(binding["independent_final_head_review"])
        command = ("pre-merge", "--pr", PR_URL, "--head", HEAD)
        self.assertTrue(self.work(token, *command, "--auto")["passed"])
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(token, *command, "--require-review")
        self.assertTrue(self.ok("/v1/writer", token)["independent_final_head_review"])
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.work(token, *command)

    def test_pre_merge_checks_source_issue_trailers_on_the_exact_head(self):
        _, token = self.checked_in_delivery(required=False, source_issue={"repository": "e/r", "number": 42})
        command = ("pre-merge", "--pr", PR_URL, "--head", HEAD)
        with patch.object(work_cli, "git_text", return_value="Deliver change\n") as read_message:
            with self.assertRaisesRegex(ValueError, "Phalanx-Full-Delivery: e/r#42"):
                self.work(token, *command)
            read_message.assert_called_once_with(None, "--no-replace-objects", "show", "-s", "--format=%B", "--no-notes",
                                                 HEAD, "--", error=ValueError)
            read_message.return_value = ("Deliver change\n\nPhalanx-Full-Delivery: e/r#42\n\n"
                                         f"Phalanx-Issue-Snapshot: {'a' * 64}\n\nCo-authored-by: Agent <a@example.com>")
            self.assertTrue(self.work(token, *command)["passed"])
            with self.assertRaisesRegex(ValueError, "not auto-merge"):
                self.work(token, *command, "--auto")
            read_message.side_effect = ValueError("commit not found")
            with self.assertRaisesRegex(ValueError, "ensure the exact PR head is available locally"):
                self.work(token, *command)

    def test_reconciler_flags_missing_stale_and_late_verdicts_without_losing_merge(self):
        for case in ("missing", "stale", "late", "approved", "same_second"):
            with self.subTest(case=case):
                binding, token = self.checked_in_delivery(required=True)
                before_review = datetime.now(UTC) - timedelta(seconds=1)
                review = self.record_review(token) if case != "missing" else None
                head = OTHER if case == "stale" else HEAD
                merged_at = before_review if case == "late" else datetime.now(UTC)
                if case == "same_second":
                    merged_at = datetime.fromisoformat(review["recorded_at"]).replace(microsecond=0)
                observed = self.observe(binding, state="closed", merged=True, head_sha=head,
                                        merge_commit=MERGE, merged_at=merged_at.isoformat())
                self.assertEqual(observed["state"]["final_output"]["merge_commit"], MERGE)
                flags = [flag for flag in self.ok("/v1/flags", RUNNER)["flags"]
                         if flag["execution_id"] == binding["id"] and
                         flag["kind"].startswith("independent_review_")]
                expected = {
                    "approved": [],
                    "same_second": ["independent_review_order_uncertain"],
                }.get(case, ["independent_review_gate_violation"])
                self.assertEqual([flag["kind"] for flag in flags], expected)
                if flags:
                    self.assertIn(head, flags[0]["reason"])
                if case != "missing":
                    events = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/timeline", OWNER)
                    verdict = next(event["details"] for event in events if event["event"] == "independent_review")
                    self.assertEqual((verdict["head"], verdict["reviewer_id"], verdict["independent"], verdict["verdict"]),
                                     (HEAD, "independent-agent-run-1", True, "APPROVE"))

    def test_successor_merge_attributes_flags_and_recent_closure_to_the_delivered_execution(self):
        flagged = {"merge_outside_check_in_target", "independent_review_gate_violation"}
        for case in ("no_successor", "missing_approval", "predecessor_observed_first", "successor_observed_first"):
            with self.subTest(case=case):
                item, first_id = self.pr_item("ready_for_check_in")
                first, token, _ = self.register(item, first_id, independent_review_charter_revision="e" * 64)
                first = self.submit(token, first, candidate=HEAD)
                first = self.submit(token, first, reviewed_candidate=HEAD)
                first = self.submit(token, first, pr_url=PR_URL)
                ready = self.observe(first)
                self.assertEqual(ready["state"]["status"], "completed")

                def first_flags():
                    return {flag["kind"] for flag in self.ok("/v1/flags", RUNNER)["flags"]
                            if flag["execution_id"] == first_id and flag["kind"] in flagged}

                second = None
                if case != "no_successor":
                    rerun = self.ok(f"/v1/items/{item}/executions/{first_id}/rerun", OWNER,
                                    {"expected_version": ready["version"], "target": "checked_in"})
                    second, token, _ = self.register(item, rerun["id"], independent_review_charter_revision="e" * 64)
                    second = self.submit(token, second, candidate=HEAD)
                    second = self.submit(token, second, reviewed_candidate=HEAD)
                    second = self.submit(token, second, pr_url=PR_URL)
                    if case != "missing_approval":
                        self.record_review(token)

                merged = dict(state="closed", merged=True, merge_commit=MERGE, merged_at=datetime.now(UTC).isoformat())
                if case != "successor_observed_first":
                    self.observe(first, **merged)
                    self.assertEqual(first_flags(), flagged)
                if second is not None:
                    delivered = self.observe(second, **merged)
                    self.assertEqual(delivered["state"]["final_output"]["merge_commit"], MERGE)
                    if case == "successor_observed_first":
                        self.observe(first, **merged)
                        with connect(self.path, mode="ro") as db:
                            stored = {row[0] for row in db.execute("SELECT kind FROM flags WHERE execution_id=?",
                                                                  (first_id,))}
                        self.assertFalse(stored & flagged)
                    self.assertEqual(first_flags(), flagged if case == "missing_approval" else set())
                    closed = f"/v1/operator/executions?kind=closed&query={item}"

                    def closed_ids(route):
                        return [row["id"] for row in self.ok(route, OWNER)["items"] if row["item_id"] == item]

                    self.assertCountEqual(closed_ids(closed), [first_id, second["id"]])
                    self.assertEqual(closed_ids(closed + "&closed_view=recent"), [second["id"]])

    def test_external_release_hold_survives_github_observation_and_is_visible(self):
        publication, token = self.publish("ready_for_check_in")
        initial = {"reason": "Release operator: Change window is closed", "trigger": "Approved change window opens"}
        held = self.submit(token, publication, pr_url=PR_URL, wait=initial)
        first_observed = self.observe(held)
        self.assertEqual(first_observed["state"]["status"], "waiting_for_external")
        self.assertEqual(first_observed["state"]["wait"], initial)
        held = self.work(token, "wait", "--version", str(first_observed["version"]),
                         "--actor", "Release operator", "--reason", "Change window is closed",
                         "--trigger", "Approved change window opens")
        observed = self.observe(held)
        self.assertEqual(observed["state"]["status"], "waiting_for_external")
        self.assertIsNone(observed["state"]["ready_revision"])
        board = self.ok(f"/v1/operator/executions/{held['id']}/timeline", OWNER)
        self.assertEqual(board["item"]["wait_reason"], "Release operator: Change window is closed")
        self.assertEqual(board["item"]["resume_trigger"], "Approved change window opens")
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        asked = self.work(token, "question", "Owner: clarify documentation scope",
                          "--handoff", "This decision is unrelated to the change window")
        route = f"/v1/items/{held['item_id']}/executions/{held['id']}"
        self.ok(route + "/reply", OWNER, {"answer": "Keep the original scope", "expected_version": asked["version"]},
                headers={"Idempotency-Key": "scope-reply"})
        resumed = self.ok("/v1/writer/attempt", token, method="POST")
        held_again = self.submit(token, resumed)
        observed = self.observe(held_again)
        self.assertEqual(observed["state"]["wait"], held["state"]["wait"])
        self.assertEqual(observed["state"]["status"], "waiting_for_external")
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.work(token, "wait", "--clear", "--version", str(first_observed["version"]))
        cleared = self.work(token, "wait", "--clear", "--version", str(observed["version"]))
        self.assertEqual(cleared["writer"]["id"], held["writer"]["id"])
        self.assertEqual(self.observe(cleared)["state"]["status"], "completed")

    def test_running_delivery_hold_replacement_ends_its_open_attempt(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL,
                               wait={"reason": "Adopter: Old receipt", "trigger": "Receipt for old head"})
        asked = self.work(token, "question", "Owner: clarify scope", "--handoff", "Keep the receipt hold")
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        self.ok(route + "/reply", OWNER, {"expected_version": asked["version"], "answer": "Continue"},
                key="scope-reply")
        running = self.ok("/v1/writer/attempt", token, method="POST")
        attempt = running["writer"]["attempt_id"]
        self.assertEqual(running["state"]["status"], "running")
        self.capacity(token, "building")
        self.capacity(token, "delivering", OTHER)
        self.observe(running, head_sha=OTHER)
        hold = {"reason": "Adopter: New receipt", "trigger": "Receipt for new head"}
        body = {"stage": "delivery", "outcome": "external_wait", "expected_version": running["version"],
                "wait": hold}
        self.ok(route + "/result", token, body, 409)
        self.ok(route + "/result", token, {**body, "attempt_id": publication["writer"]["attempt_id"]}, 409)
        self.ok(route + "/result", token, {**body, "attempt_id": attempt,
                "expected_version": asked["version"]}, 409)
        held = self.work(token, "wait", "--version", str(running["version"]), "--attempt", attempt,
                         "--actor", "Adopter", "--reason", "New receipt", "--trigger", "Receipt for new head")
        self.assertEqual(held["state"]["status"], "waiting_for_external")
        self.assertEqual(held["state"]["external_hold"], hold)
        self.assertEqual(held["state"]["external_hold_head"], OTHER)
        self.assertEqual(held["writer"]["id"], running["writer"]["id"])
        self.assertIsNone(held["writer"]["attempt_id"])
        self.assertIsNone(held["state"]["ready_revision"])
        body["expected_version"] = held["version"]
        self.ok(route + "/result", token, {**body, "attempt_id": attempt}, 409)
        malformed = self.ok(route + "/result", token, {**body, "attempt_id": attempt, "wait": None}, 422)
        self.assertIn("omit attempt_id", malformed["detail"][0]["msg"])

    def test_running_delivery_hold_replacement_without_attempt_updates_wake_flags(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL,
                               wait={"reason": "Adopter: Old receipt", "trigger": "Receipt for old head"})
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        self.ok(route + "/writer", RUNNER, {"captain_id": self.captain["id"],
                "writer_id": delivery["writer"]["id"], "session_id": "busy-delivery", "state": "busy"},
                method="PATCH")
        observed = self.observe(delivery, head_sha=OTHER)
        # Model a retained running delivery with no open attempt.
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=json_set(state_json, '$.status', 'running', '$.wait', NULL)"
                       " WHERE id=?", (delivery["id"],))
            started = (datetime.now(UTC) - timedelta(hours=3)).isoformat(timespec="microseconds")
            db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?", (started, delivery["id"]))
            db.execute("UPDATE operator_progress SET last_advanced_at=? WHERE execution_id=?", (started, delivery["id"]))
            db.execute("UPDATE writers SET confirmed_at=? WHERE id=?", (started, delivery["writer"]["id"]))
        flags = lambda: {flag["kind"]: flag["reason"] for flag in
                         shift.status(lambda path: self.ok(path, RUNNER), {"repositories": ["repo"]})["flags"]
                         if flag["execution_id"] == delivery["id"]}
        self.assertLessEqual({"active_overdue", "no_progress"}, flags().keys())
        held = self.work(token, "wait", "--version", str(observed["version"]), "--actor", "Adopter",
                         "--reason", "New receipt", "--trigger", "Receipt for new head")
        self.assertEqual(held["state"]["status"], "waiting_for_external")
        self.assertEqual(held["state"]["external_hold"], {"reason": "Adopter: New receipt",
                                                          "trigger": "Receipt for new head"})
        self.assertFalse({"active_overdue", "no_progress", "head_drift"} & flags().keys())
        drifted = self.observe(held, head_sha=HEAD, checks="failed", mergeable=False)
        self.assertEqual(drifted["state"]["candidate"], HEAD)
        self.assertIn("held candidate " + OTHER, flags()["head_drift"])
        with self.subTest("failure flags describe the current PR head"):
            self.assertLessEqual({"checks_failed", "merge_conflict"}, flags().keys())
        self.assertTrue(self.capacity(token, "building")["writer"]["building"])
        with self.subTest("a stalled writer building on held delivery still raises flags"):
            self.assertLessEqual({"active_overdue", "no_progress"}, flags().keys())
        self.capacity(token, "delivering", HEAD)
        self.assertFalse({"active_overdue", "no_progress", "head_drift"} & flags().keys())
        self.work(token, "wait", "--version", str(drifted["version"]), "--clear")
        self.assertLessEqual({"active_overdue", "no_progress"}, flags().keys())
        self.assertNotIn("head_drift", flags())

    def test_work_hold_parks_open_attempt_and_queued_development_until_cleared(self):
        item_id, execution_id = self.pr_item("checked_in")
        binding, token, _ = self.register(item_id, execution_id)
        attempt = binding["writer"]["attempt_id"]
        hold = ("--actor", "Owner", "--reason", "Hold for a fresh hosted miss", "--trigger", "A fresh hosted miss")
        held = self.work(token, "wait", "--version", str(binding["version"]), "--attempt", attempt, *hold)
        self.assertEqual((held["state"]["stage"], held["state"]["status"]), ("development", "waiting_for_external"))
        self.assertEqual(held["state"]["wait"], {"reason": "Owner: Hold for a fresh hosted miss",
                                                 "trigger": "A fresh hosted miss"})
        self.assertIsNone(held["writer"]["attempt_id"])
        self.assertFalse(held["writer"]["building"])
        self.assertEqual(self.ok("/v1/writer/attempt", token, method="POST")["state"]["status"], "waiting_for_external")
        board = self.ok(f"/v1/operator/executions/{execution_id}/timeline", OWNER)["item"]
        self.assertEqual((board["wait_reason"], board["resume_trigger"]),
                         ("Owner: Hold for a fresh hosted miss", "A fresh hosted miss"))
        with write_transaction(self.path) as db:
            db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?",
                       ((datetime.now(UTC) - timedelta(minutes=91)).isoformat(timespec="microseconds"), execution_id))
        overdue = lambda: [flag for flag in self.ok("/v1/flags", RUNNER)["flags"]
                           if flag["kind"] == "active_overdue" and flag["execution_id"] == execution_id]
        self.assertEqual(overdue(), [])

        route = f"/v1/items/{item_id}/executions/{execution_id}/result"
        clear = {"stage": "development", "outcome": "external_wait", "wait": None}
        self.ok(route, token, {**clear, "expected_version": binding["version"]}, 409)
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.work(token, "wait", "--clear", "--version", str(binding["version"]))
        resumed = self.work(token, "wait", "--clear", "--version", str(held["version"]))
        self.assertIsNone(resumed["state"]["wait"])
        self.assertIn(resumed["state"]["status"], {"queued", "running"})
        self.assertEqual(len(overdue()), 1)

        current = self.ok("/v1/writer/attempt", token, method="POST")
        question = self.work(token, "question", "Owner: probe now or wait?", "--attempt",
                             current["writer"]["attempt_id"], "--handoff", "Probe plan is ready")
        self.ok(route.replace("/result", "/reply"), OWNER, {"answer": "Hold for a fresh hosted miss",
                                                            "expected_version": question["version"]},
                headers={"Idempotency-Key": "hold-reply"})
        queued = self.ok("/v1/writer", token)
        self.assertEqual((queued["state"]["status"], queued["writer"]["attempt_id"]), ("queued", None))
        held = self.work(token, "wait", "--version", str(queued["version"]), *hold)
        self.assertEqual(held["state"]["status"], "waiting_for_external")
        self.assertEqual(overdue(), [])

        _, other_token, _ = self.register(*self.pr_item("checked_in"))
        self.ok(route, other_token, {**clear, "expected_version": held["version"]}, 403)
        captain_hold = f"/v1/items/{item_id}/executions/{execution_id}/hold"
        self.ok(captain_hold, RUNNER, {"captain_id": self.captain["id"], "expected_version": queued["version"],
                                       "wait": None}, 409)
        cleared = self.ok(captain_hold, RUNNER, {"captain_id": self.captain["id"],
                                                 "expected_version": held["version"], "wait": None})
        self.assertEqual((cleared["state"]["status"], cleared["state"]["wait"]), ("queued", None))

    def test_captain_hold_removes_unlaunched_work_from_pickup_until_cleared(self):
        item_id, execution_id = self.pr_item("checked_in")
        status = lambda: shift.status(lambda route: self.ok(route, RUNNER), {"repositories": ["repo"]})
        self.assertIn(item_id, status()["pickup_candidates"])
        version = self.ok(f"/v1/items/{item_id}", OWNER)["execution"]["version"]
        calls = []

        def api(route, body=None, key=None):
            calls.append(key)
            return self.ok(route, RUNNER, body, headers={"Idempotency-Key": key})

        arguments = Namespace(captain=self.captain["id"], item=item_id, execution=execution_id, version=version,
                              reason="Wait for the upstream release", actor="Owner", trigger="Upstream v2 ships",
                              clear=False)
        held = shift_cli._hold_command(api, arguments)
        self.assertEqual(held["state"]["wait"], {"reason": "Owner: Wait for the upstream release",
                                                 "trigger": "Upstream v2 ships"})
        self.assertEqual(shift_cli._hold_command(api, arguments), held)
        self.assertNotIn(item_id, status()["pickup_candidates"])
        with self.assertRaisesRegex(ShiftError, "--clear alone"):
            shift_cli._hold_command(api, Namespace(**{**vars(arguments), "clear": True}))
        cleared = shift_cli._hold_command(api, Namespace(**{**vars(arguments), "version": held["version"], "clear": True,
                                                            "reason": None, "actor": None, "trigger": None}))
        self.assertEqual(cleared["state"]["status"], "queued")
        self.assertIn(item_id, status()["pickup_candidates"])
        self.assertEqual(calls[0], calls[1])

    def external_api(self):
        def api(route, body=None, key=None):
            status, response = self.request(route, RUNNER, body, headers={"Idempotency-Key": key} if key else {})
            if status != 200:
                raise APIError(json.dumps(response), status, response)
            return response
        return api

    def merged_pull(self, **fields):
        from phalanx.github import PullRequest
        values = {"number": 7, "node_id": "PR_7", "url": PR_URL, "state": "closed", "draft": False, "merged": True,
                  "head_sha": HEAD, "head_ref": "owner-fix", "head_owner": "e", "head_repository": "e/r",
                  "base_sha": BASE, "base_ref": "main", "base_repository": "e/r", "merge_commit_sha": MERGE,
                  "mergeable": None, "merged_at": "2026-12-24T01:02:03Z"}
        pull = PullRequest(**{**values, **fields})
        return lambda owner, name: Namespace(get_pull_request=lambda number: pull)

    def test_captain_records_externally_merged_work_and_repairs_a_cancelled_execution(self):
        from phalanx.external_delivery import ExternalDeliveryError, record_external_delivery
        item_id, execution_id = self.pr_item("checked_in")
        api, captain = self.external_api(), self.captain["id"]
        record = lambda pr=PR_URL, **options: record_external_delivery(
            api, item_id, pr, "Owner merged it by hand", base_branch="main", captain_id=captain,
            **{"github_client": self.merged_pull(), **options})
        for pr, client, message in (
                ("https://github.com/e/other/pull/7", None, "another repository"),
                (PR_URL, self.merged_pull(merged=False, merge_commit_sha=None, merged_at=None, state="open"),
                 "not merged"),
                (PR_URL, self.merged_pull(base_ref="release"), "not the item's target branch main")):
            with self.subTest(message=message), self.assertRaisesRegex(ExternalDeliveryError, message):
                record(pr, **({"github_client": client} if client else {}))
        inspected = self.version(item_id)
        self.ok(f"/v1/items/{item_id}/executions/{execution_id}/cancel", OWNER,
                {"expected_version": inspected, "reason": "Obsolete"}, headers={"Idempotency-Key": "obsolete"})
        dependent = self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "After it", "target": "report",
                                                  "dependencies": [{"upstream_id": item_id, "milestone": "checked_in"}]}, 201)
        self.assertTrue(dependent["execution"]["unmet_dependencies"][0]["stranded"])
        with self.assertRaisesRegex(APIError, "explicit repair"):
            record()
        cancelled = self.version(item_id)
        repaired = record(repair=True, execution_id=execution_id, version=cancelled)
        self.assertEqual(repaired["state"]["status"], "completed")
        self.assertEqual(repaired["state"]["final_output"]["merge_commit"], MERGE)
        self.assertEqual(record(repair=True, execution_id=execution_id, version=cancelled), repaired)
        with self.assertRaisesRegex(APIError, "only to a cancelled execution"):
            record(repair=True)
        downstream = self.ok(f"/v1/items/{dependent['id']}", OWNER)["execution"]
        self.assertEqual(downstream["state"]["status"], "queued")
        self.assertEqual(downstream["unmet_dependencies"], [])
        timeline = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/timeline", OWNER)
        details = next(event["details"] for event in timeline if event["event"] == "external_delivery")
        self.assertEqual((details["repair"], details["previous_status"], details["captain_id"]),
                         (True, "cancelled", captain))

    def test_exact_head_decision_can_be_retired_for_rework_without_owner_approval(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.capacity(token, "building")
        delivery = {**self.capacity(token, "delivering"), "version": self.observe(delivery)["version"]}
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        question = {"prompt": "Release this exact candidate?", "handoff": "Keep CI and review gates intact"}
        result = {"stage": "delivery", "outcome": "needs_input", "question": question,
                  "expected_version": delivery["version"]}
        self.ok(route + "/result", token, {**result, "decision_head": OTHER}, 409)
        asked = self.work(token, "question", question["prompt"], "--handoff", question["handoff"],
                          "--decision-head", HEAD)
        self.assertEqual(len(self.ok("/v1/owner/inbox", OWNER)), 1)
        current = self.steer(asked, "ready_for_check_in")["execution"]
        revoked = self.observe(asked, head_sha=OTHER)
        self.assertEqual((revoked["state"]["status"], revoked["state"]["ready_revision"]),
                         ("waiting_for_input", None))
        review = self.record_review(token)
        self.assertGreater(review["version"], revoked["version"])
        current = self.ok("/v1/writer", token)
        self.assertEqual(current["version"], review["version"])
        board = self.ok(f"/v1/operator/executions/{asked['id']}/timeline", OWNER)
        self.assertEqual(board["question"]["prompt"], question["prompt"])
        retire = {"stage": "delivery", "outcome": "question_obsolete", "expected_version": current["version"],
                  "wait": {"reason": "Independent review requires code changes", "trigger": "Acquire Building"}}
        self.ok(route + "/result", token, {**retire, "decision_head": OTHER}, 409)
        self.ok(route + "/result", token, {**retire, "decision_head": HEAD,
                                           "expected_version": asked["version"]}, 409)
        resumed = self.work(token, "resume-rework", "--version", str(current["version"]),
                            "--decision-head", HEAD, "--reason", retire["wait"]["reason"])
        self.assertEqual(resumed["writer"]["id"], asked["writer"]["id"])
        self.assertIsNone(resumed["last_reply"])
        self.assertIsNone(resumed["state"]["ready_revision"])
        self.assertFalse(resumed["writer"]["building"])
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.assertIsNone(self.ok(f"/v1/operator/executions/{asked['id']}/timeline", OWNER)["question"])
        self.ok(route + "/reply", OWNER, {"answer": "Release", "expected_version": asked["version"]}, 409,
                headers={"Idempotency-Key": "late-release"})
        self.assertNotEqual(self.observe(resumed)["state"]["status"], "completed")
        self.assertTrue(self.capacity(token, "building")["writer"]["building"])
        timeline = self.ok(route + "/timeline", OWNER)
        obsolete = next(event["details"] for event in timeline
                        if event["details"].get("outcome") == "question_obsolete")
        self.assertEqual(obsolete["decision_head"], HEAD)
        self.assertEqual(obsolete["wait"]["reason"], retire["wait"]["reason"])
        self.assertFalse(any(event["event"] == "reply" for event in timeline))

    def test_repair_retirement_refuses_new_reservation_without_a_version_change(self):
        item, execution = self.item()
        initial, token, _ = self.register(item, execution)
        asked = self.submit(token, initial, outcome="needs_input", question={
            "prompt": "Would this report be redundant?", "handoff": "Inspect the canonical source"})
        self.withdraw_binding(asked)
        inspected = self.version(item)
        reserved, _, _ = self.register(item, execution)
        self.assertEqual(reserved["version"], inspected)
        self.assertIsNone(reserved["writer"]["attempt_id"])
        route = f"/v1/items/{item}/executions/{execution}"
        response = self.ok(route + "/cancel", OWNER, {
            "expected_version": inspected, "reason": "Verified same output elsewhere", "repair_retirement": True}, 409)
        self.assertIn("active reservation", json.dumps(response))
        self.assertEqual(self.version(item), inspected)

    def test_repair_retirement_refuses_a_published_draft_back_in_self_review(self):
        publication, token = self.publish("ready_for_check_in", publication_mode="draft")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        rework = self.observe(delivery, draft=True, head_sha=OTHER)
        self.assertEqual(rework["state"]["stage"], "self_review")
        self.withdraw_binding(delivery)
        inspected = self.version(delivery["item_id"])
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        response = self.ok(route + "/cancel", OWNER, {
            "expected_version": inspected, "reason": "Alleged duplicate", "repair_retirement": True}, 409)
        self.assertIn("before any possible publication", json.dumps(response))
        self.assertEqual(self.version(delivery["item_id"]), inspected)

    def test_queued_target_steering_preserves_output_type_and_versions(self):
        item_id, execution_id = self.pr_item("ready_for_check_in")
        binding = dict(self.ok(f"/v1/items/{item_id}", OWNER)["execution"], item_id=item_id)
        self.steer(binding, "report", code=409)
        changed = self.steer(binding, "checked_in", steered_by="captain")
        self.assertEqual((changed["target"], changed["execution"]["state"]["target"]),
                         ("checked_in", "checked_in"))
        self.steer(binding, "ready_for_check_in", code=409)
        changed = self.steer(changed["execution"], "ready_for_check_in")
        self.assertEqual(changed["target"], "ready_for_check_in")
        report_id, _ = self.item()
        report = dict(self.ok(f"/v1/items/{report_id}", OWNER)["execution"], item_id=report_id)
        self.steer(report, "checked_in", code=409)
        self.steer(report, "ready_for_check_in", code=409)
        binding, token, _ = self.register(item_id, execution_id)
        self.steer(binding, "checked_in")
        binding = self.ok("/v1/writer", token)
        reviewed = self.submit(token, binding, candidate=HEAD)
        self.assertEqual((reviewed["state"]["stage"], reviewed["state"]["target"]),
                         ("self_review", "checked_in"))

    def test_delivery_target_steering_records_actor_and_completed_ready_requires_rerun(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.steer(binding, "report", code=409)
        self.steer(binding, "checked_in", code=409, goal="Not a target-only edit")
        for target, actor in (("checked_in", "captain"), ("ready_for_check_in", "owner")):
            before = binding["state"]["target"]
            changed = self.steer(binding, target, steered_by=actor)
            binding = changed["execution"]
            self.assertEqual((changed["target"], binding["state"]["target"]), (target, target))
            self.assertEqual((binding["state"]["stage"], binding["state"]["status"]),
                             ("delivery", "waiting_for_external"))
            timeline = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/timeline", OWNER)
            self.assertEqual(timeline[-1]["event"], "steer")
            self.assertEqual(timeline[-1]["details"],
                             {"before": {"target": before}, "after": {"target": target}, "steered_by": actor,
                              "actor": "owner"})
        done = dict(self.observe(binding), item_id=binding["item_id"])
        self.assertEqual(done["state"]["status"], "completed")
        self.steer(done, "checked_in", code=409)
        rerun = self.ok(f"/v1/items/{done['item_id']}/executions/{done['id']}/rerun", OWNER,
                        {"expected_version": done["version"], "target": "checked_in"})
        self.assertNotEqual(rerun["id"], done["id"])
        self.assertEqual(rerun["state"]["target"], "checked_in")

    def test_delivery_criteria_steering_is_owner_versioned_audited_and_preserves_writer(self):
        original = ["Timing target: 5 seconds", "No data loss"]
        criteria = ["Ordinary timing target: 5 seconds; measured 7 seconds after two rounds; "
                    "Captain tracks follow-up profiling", "No data loss"]
        for mode in ("ready", "draft"):
            with self.subTest(mode=mode):
                publication, token = self.publish(
                    "checked_in", acceptance_criteria=original, publication_mode=mode)
                delivery = self.submit(token, publication, pr_url=PR_URL)
                if mode == "ready":
                    self.capacity(token, "building")
                    delivery = self.ok("/v1/writer", token)
                route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
                payload = {"expected_version": delivery["version"],
                           "acceptance_criteria": criteria, "steered_by": "captain"}
                key = f"criteria-{mode}"
                headers = {"Idempotency-Key": key}
                for forbidden in (RUNNER, token):
                    self.ok(route, forbidden, payload, 403, method="PATCH", headers=headers)
                changed = self.ok(route, OWNER, payload, method="PATCH", headers=headers)
                self.assertEqual(self.ok(route, OWNER, payload, method="PATCH", headers=headers), changed)
                self.ok(route, OWNER, payload, 409, method="PATCH",
                        headers={"Idempotency-Key": f"{key}-stale"})
                self.assertEqual(changed["acceptance_criteria"], criteria)
                self.assertEqual(changed["execution"]["version"], delivery["version"] + 1)
                self.assertEqual(changed["execution"]["state"], delivery["state"])
                current = self.ok("/v1/writer", token)
                self.assertEqual(current["writer"], delivery["writer"])
                self.assertEqual(current["state"], delivery["state"])
                timeline = self.ok(route + "/timeline", OWNER)
                self.assertEqual(timeline[-1]["event"], "steer")
                self.assertEqual(timeline[-1]["details"], {
                    "before": {"acceptance_criteria": original},
                    "after": {"acceptance_criteria": criteria}, "steered_by": "captain",
                    "actor": "owner"})

    def test_ordinary_missed_target_records_matched_evidence_and_delivers_after_budget(self):
        criteria = ["Ordinary aspirational latency target: 2 seconds; two optimization rounds",
                    "Correctness, exact-head independent review and required CI remain hard"]
        item_id, execution_id = self.pr_item("checked_in", acceptance_criteria=criteria)
        binding, token, _ = self.register(item_id, execution_id)
        reviewed = self.submit(token, binding, candidate=HEAD)
        evidence = ("Same 326 test IDs in manifest sha256:" + "e" * 64
                    + "; Windows/Python 3.14; baseline 5.0s; round 1 3.8s; round 2 3.1s. "
                    "Remaining ordinary miss 1.1s; not met. Captain follow-up: profile CLI startup. "
                    "Owner's current direction: check in ordinary improvements, no redundant approval.")
        publication = self.submit(token, reviewed, reviewed_candidate=HEAD, review_notes=evidence)
        delivery = self.submit(token, publication, pr_url=PR_URL)
        route = f"/v1/items/{item_id}/executions/{execution_id}"
        timeline = self.ok(route + "/timeline", OWNER)
        self.assertIn(evidence, [event["details"].get("review_notes") for event in timeline])
        self.assertEqual(self.ok(f"/v1/items/{item_id}", OWNER)["acceptance_criteria"], criteria)
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.assertFalse(delivery["writer"]["building"])
        self.assertEqual(self.observe(delivery, checks="waiting")["state"]["status"], "waiting_for_external")
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_external")
        merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE,
                              merge_method="merge",
                              merged_at=datetime.now(UTC).isoformat())
        self.assertEqual(merged["state"]["status"], "completed")

    def test_delivery_hard_contract_question_is_visible_and_owner_reply_resumes_same_writer(self):
        publication, token = self.publish(
            "checked_in", acceptance_criteria=["Explicit hard resource contract: peak memory <= 1 GiB"])
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.capacity(token, "building")
        delivery = self.capacity(token, "delivering")
        ready = self.observe(delivery)
        self.assertEqual(ready["state"]["ready_revision"], {"head": HEAD, "base": BASE})
        delivery = {**delivery, "version": ready["version"], "state": ready["state"]}
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        parser = ArgumentParser()
        work_cli.configure_work_parser(parser.add_subparsers().add_parser("work"))
        args = parser.parse_args([
            "work", "question", "Owner: explicit 1 GiB memory contract missed at 1.2 GiB after two rounds",
            "--option", "Keep contract; optimize memory", "--option", "Approve specified revised contract",
            "--default", "Keep contract; optimize memory",
            "--handoff", "Same workload and test manifest; baseline 1.5 GiB, rounds 1.3/1.2 GiB. "
            "Resume this writer on versioned owner reply; preserve all other hard gates."])
        with patch.object(work_cli, "credential", return_value=(self.url, token)), patch("builtins.print") as output:
            work_cli.run_work(args)
        asked = json.loads(output.call_args.args[0])
        self.assertEqual((asked["state"]["stage"], asked["state"]["status"]),
                         ("delivery", "waiting_for_input"))
        self.assertEqual(asked["state"]["wait"]["trigger"], "owner reply")
        self.assertEqual(asked["writer"], delivery["writer"])
        inbox = self.ok("/v1/owner/inbox", OWNER)
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["question"]["prompt"], args.prompt)
        self.assertEqual(inbox[0]["question"]["options"], args.options)
        self.assertEqual(inbox[0]["question"]["proposed_default"], args.proposed_default)
        self.assertEqual(inbox[0]["question"]["handoff"], args.handoff)
        payload = {"attempt_id": None, "stage": "delivery", "outcome": "needs_input",
                   "expected_version": delivery["version"], "question": inbox[0]["question"]}
        headers = {"Idempotency-Key": f"{delivery['id']}-question-{delivery['version']}"}
        self.assertEqual(self.ok(route + "/result", token, payload, headers=headers), asked)
        self.ok(route + "/result", token, {**payload, "expected_version": asked["version"]}, 409)
        with connect(self.path) as db:
            event = db.execute(
                "SELECT attempt_id, details_json FROM transition_history WHERE execution_id=? AND version=?",
                (delivery["id"], asked["version"]),
            ).fetchone()
            self.assertIsNone(event["attempt_id"])
            self.assertEqual(json.loads(event["details_json"])["writer_id"], delivery["writer"]["id"])
        board = self.ok(f"/v1/operator/executions/{delivery['id']}/timeline", OWNER)
        self.assertEqual(board["question"], inbox[0]["question"])
        self.assertEqual(self.observe(delivery)["state"]["status"], "waiting_for_input")
        self.ok(route + "/result", token, {"stage": "delivery", "outcome": "question_obsolete",
               "expected_version": asked["version"], "decision_head": HEAD,
               "wait": {"reason": "Attempt to bypass the contract", "trigger": "Acquire Building"}}, 409)
        with patch.object(work_cli, "credential", return_value=(self.url, token)):
            with self.assertRaisesRegex(ValueError, "An attempt ID is required"):
                work_cli.run_work(args)
        self.assertEqual(self.ok("/v1/writer", token)["version"], asked["version"])
        answer = {"expected_version": asked["version"], "answer": "Keep the hard contract; optimize memory"}
        self.ok(route + "/reply", token, answer, 403, headers={"Idempotency-Key": "writer-answer"})
        steered = self.steer(asked, "ready_for_check_in")["execution"]
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER)[0]["question"], inbox[0]["question"])
        self.ok(route + "/reply", OWNER, answer, 409, headers={"Idempotency-Key": "stale-answer"})
        with self.assertRaisesRegex(APIError, "Only a checked_in, ready delivery"):
            self.work(token, "pre-merge", "--pr", PR_URL, "--head", HEAD, "--require-review")
        audit = self.ok("/v1/owner/inbox", OWNER)[0]
        self.assertGreater(audit["version"], steered["version"])
        self.assertEqual(audit["question"], inbox[0]["question"])
        revoked = self.observe(delivery, head_sha=OTHER)
        self.assertEqual((revoked["state"]["status"], revoked["state"]["ready_revision"]),
                         ("waiting_for_input", None))
        self.assertEqual(self.ok(route + "/timeline", OWNER)[-1]["event"], "ready_revoked")
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER)[0]["question"], inbox[0]["question"])
        review = self.record_review(token)
        current = self.ok("/v1/owner/inbox", OWNER)[0]
        self.assertEqual(current["version"], review["version"])
        self.assertEqual(current["question"], inbox[0]["question"])
        self.assertEqual(self.ok(f"/v1/operator/executions/{delivery['id']}/timeline", OWNER)["question"],
                         current["question"])
        replied = self.ok(route + "/reply", OWNER, {**answer, "expected_version": current["version"]},
                          headers={"Idempotency-Key": "owner-answer"})
        self.assertEqual(replied["state"]["status"], "queued")
        timeline = self.ok(route + "/timeline", OWNER)
        reply = next(event["details"] for event in timeline if event["event"] == "reply")
        self.assertEqual((reply["question"], reply["wait_version"]), (current["question"], current["version"]))
        self.assertIsNone(self.ok(f"/v1/operator/executions/{delivery['id']}/timeline", OWNER)["question"])
        resumed = self.ok("/v1/writer/attempt", token, method="POST")
        self.assertEqual(resumed["writer"]["id"], delivery["writer"]["id"])
        self.assertIsNotNone(resumed["writer"]["attempt_id"])
        self.assertEqual(resumed["last_reply"]["answer"], answer["answer"])
        self.assertEqual(resumed["state"]["stage"], "delivery")
        self.assertFalse(resumed["writer"]["building"])
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        waiting = self.submit(token, resumed)
        self.assertEqual(waiting["state"]["status"], "waiting_for_external")
        self.assertIsNone(waiting["writer"]["attempt_id"])
        self.assertEqual(self.ok(f"/v1/items/{delivery['item_id']}", OWNER)["acceptance_criteria"],
                         ["Explicit hard resource contract: peak memory <= 1 GiB"])
        replacement = {"prompt": "Review the revised synthetic workload?", "handoff": "Read the new workload results",
                       "options": ["Review", "Defer"], "proposed_default": "Review"}
        self.ok(route + "/result", token, {**payload, "expected_version": waiting["version"],
                                           "question": replacement})
        self.record_review(token, source="Review result 2")
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER)[0]["question"], replacement)

    def test_missing_runner_mapping_keeps_registered_work_queued_without_an_owner_question(self):
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "other", "remote": "https://github.com/e/o.git"})[0], 200)
        captain = f"/v1/captains/{self.captain['id']}"
        beat = {"charter_revision": "c1", "wake_count": 1, "state": "active"}
        filed = self.ok("/v1/items", OWNER, {"repository_id": "other", "goal": "Registered, unmapped"}, 201)
        route = f"/v1/operator/items/{filed['id']}"
        item = self.ok(route, OWNER)["item"]
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["pickup"]["code"], "repository_blocked")
        self.assertIn("no checkout mapping on a live Captain runner", item["pickup"]["reason"])
        self.assertIn("phalanx onboard", item["pickup"]["trigger"])
        self.assertEqual(self.ok("/v1/owner/inbox", OWNER), [])
        self.ok(captain, RUNNER, {**beat, "pickup": {
            "repositories": {"repo": None, "other": None}, "charter_repositories": ["repo"]}}, method="PUT")
        self.assertEqual(self.ok(route, OWNER)["item"]["pickup"]["captain_ids"], [self.captain["id"]])

    def test_attempt_free_question_cannot_bypass_attempt_stage_version_or_stop_fences(self):
        publication, token = self.publish("checked_in")
        route = f"/v1/items/{publication['item_id']}/executions/{publication['id']}"
        body = {"stage": "delivery", "outcome": "needs_input",
                "expected_version": publication["version"],
                "question": {"prompt": "Owner authority missing: choose grant or defer",
                             "options": ["Grant scoped authority", "Defer"],
                             "handoff": "Resume the same writer after owner reply"}}
        self.ok(route + "/result", token, body, 409)
        delivery = self.submit(token, publication, pr_url=PR_URL)
        self.ok(route + "/result", token, body, 409)
        body["expected_version"] = delivery["version"]
        self.ok(route + "/result", OWNER, body, 403)
        self.ok(route + "/result", RUNNER, body, 403)
        self.ok(route + "/result", token, {**body, "outcome": "succeeded", "question": None}, 422)
        _, other_token, _ = self.register(*self.item())
        self.ok(route + "/result", other_token, body, 403)
        self.ok(route + "/result", token, {**body, "stage": "publication"}, 422)
        stopped = self.ok(route + "/cancel", OWNER,
                          {"expected_version": delivery["version"], "reason": "Owner stop"})
        self.ok(route + "/result", token, {**body, "expected_version": stopped["version"]}, 409)
        self.assertEqual(self.ok("/v1/writer", token)["state"], stopped["state"])

    def test_delivery_input_wait_cancel_and_failure_retain_writer_until_stop_or_verified_merge(self):
        for action, disposition in (("cancel", "cancelled"), ("close-failure", "failed")):
            with self.subTest(action=action):
                publication, token = self.publish("checked_in")
                delivery = self.submit(token, publication, pr_url=PR_URL)
                asked = self.submit(token, delivery, outcome="needs_input", question={
                    "prompt": "Owner authority missing: choose grant or defer",
                    "options": ["Grant scoped authority", "Defer"],
                    "handoff": "Resume this same writer after the owner reply"})
                route = f"/v1/items/{asked['item_id']}/executions/{asked['id']}"
                stopped = self.ok(route + "/" + action, OWNER,
                                  {"expected_version": asked["version"], "reason": "Owner stop"})
                self.assertEqual((stopped["state"]["status"], stopped["state"]["stopping"],
                                  stopped["state"]["pending_output"]),
                                 ("waiting_for_external", disposition, None))
                current = self.ok("/v1/writer", token)
                self.assertEqual(current["writer"], asked["writer"])
                self.register(asked["item_id"], asked["id"], code=409)
                if action == "cancel":
                    withdrawn = self.ok(route + "/writer/withdraw", RUNNER, {
                        "captain_id": self.captain["id"], "writer_id": asked["writer"]["id"],
                        "stopped": True, "reason": "Exact native writer stopped; effects reconciled"})
                    self.assertEqual(withdrawn["state"]["pending_output"], "cancelled")
                    self.assertIsNotNone(withdrawn["writer"]["ended_at"])
                    self.ok("/v1/writer", token, code=401)
                else:
                    merged = self.observe(delivery, state="closed", merged=True, merge_commit=MERGE)
                    self.assertEqual(merged["state"]["status"], "completed")
                    self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
                    self.ok("/v1/writer", token, code=401)

    def test_delivery_criteria_steering_refuses_mixed_active_stopping_and_terminal_work(self):
        publication, token = self.publish("ready_for_check_in")
        route = f"/v1/items/{publication['item_id']}/executions/{publication['id']}"
        payload = {"expected_version": publication["version"], "acceptance_criteria": ["Updated"]}
        self.ok(route, OWNER, payload, 409, method="PATCH")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        payload["expected_version"] = delivery["version"]
        for fields in ({"goal": "Different work"}, {"target": "checked_in"},
                       {"dependencies": []}, {"acceptance_criteria": None}):
            self.ok(route, OWNER, {**payload, **fields}, 409, method="PATCH")
        self.assertEqual(self.ok("/v1/writer", token)["version"], delivery["version"])
        completed = self.observe(delivery)
        payload["expected_version"] = completed["version"]
        self.ok(route, OWNER, payload, 409, method="PATCH")

        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        route = f"/v1/items/{delivery['item_id']}/executions/{delivery['id']}"
        stopping = self.ok(route + "/cancel", OWNER,
                           {"expected_version": delivery["version"], "reason": "Owner stop"})
        self.ok(route, OWNER, {"expected_version": stopping["version"],
                              "acceptance_criteria": ["Updated"]}, 409, method="PATCH")


class WriterDeliveryTest(WriterBase, unittest.TestCase):
    def test_verified_primary_merge_flags_ready_only_target_without_losing_delivery(self):
        for target in ("ready_for_check_in", "checked_in"):
            with self.subTest(target=target):
                binding, token = self.publish(target)
                binding = self.submit(token, binding, pr_url=PR_URL)
                merged = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
                self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
                flags = [flag for flag in self.ok("/v1/flags", RUNNER)["flags"]
                         if flag["execution_id"] == binding["id"] and flag["kind"] == "merge_outside_check_in_target"]
                self.assertEqual(len(flags), int(target == "ready_for_check_in"))
                if flags:
                    self.assertIn(PR_URL, flags[0]["reason"])
                    self.assertIn(target, flags[0]["reason"])
                    self.assertIn("review-flag", flags[0]["recovery"])

    def test_merge_violations_stay_open_until_a_captain_or_the_owner_records_a_review(self):
        for reviewer, token in (("captain", RUNNER), ("owner", OWNER)):
            with self.subTest(reviewer=reviewer):
                binding, writer = self.publish("ready_for_check_in")
                binding = self.submit(writer, binding, pr_url=PR_URL)
                self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
                item, execution = binding["item_id"], binding["id"]
                key = {"kind": "merge_outside_check_in_target", "item_id": item, "execution_id": execution}
                kinds = lambda: [flag["kind"] for flag in self.ok("/v1/flags", OWNER)["flags"]
                                 if flag["execution_id"] == execution]
                route = f"/v1/items/{item}/executions/{execution}/flag-review"
                body = {"kind": key["kind"], "outcome": "The owner merged it on purpose",
                        "captain_id": self.captain["id"] if reviewer == "captain" else None}
                self.ok("/v1/flags/clear", RUNNER, key, 409)
                self.ok(route, RUNNER, dict(body, captain_id=None), 403)
                self.ok(route, token, dict(body, outcome=" "), 422)
                self.ok(route, token, dict(body, kind="deployment_failed"), 409)
                self.assertEqual(kinds(), [key["kind"]])
                self.assertEqual(self.ok(route, token, body)["outcome"], body["outcome"])
                self.assertEqual(kinds(), [])
                self.ok(route, token, body, 404)
                # Observing the same merge again never reopens it.
                self.observe(binding, state="closed", merged=True, merge_commit=MERGE, additions=17)
                self.assertEqual(kinds(), [])
                event, = [event for event in self.ok(f"/v1/items/{item}/executions/{execution}/timeline", OWNER)
                          if event["event"] == "merge_flag_reviewed"]
                self.assertEqual((event["details"]["kind"], event["details"]["outcome"], event["details"]["captain_id"]),
                                 (key["kind"], body["outcome"], body["captain_id"]))
                self.assertIn(PR_URL, event["details"]["flag_reason"])
                shown = self.ok(f"/v1/operator/executions/{execution}/timeline", OWNER)["events"]
                self.assertTrue(any(body["outcome"] in (row["reason"] or "") for row in shown))

    def test_recorded_holds_replace_the_overdue_flag_only_with_a_reason_and_an_owner(self):
        publication, token = self.publish("checked_in")
        delivery = self.submit(token, publication, pr_url=PR_URL)
        execution = delivery["id"]
        with write_transaction(self.path) as db:
            db.execute("UPDATE attempts SET started_at=? WHERE execution_id=?",
                       ((datetime.now(UTC) - timedelta(hours=3)).isoformat(timespec="microseconds"), execution))

        def overdue():
            return [flag["reason"] for flag in self.ok("/v1/flags", RUNNER)["flags"]
                    if flag["kind"] == "active_overdue" and flag["execution_id"] == execution]

        def shown():
            return self.ok(f"/v1/operator/executions/{execution}/timeline", OWNER)["item"]

        route = f"/v1/items/{delivery['item_id']}/executions/{execution}/result"
        self.assertEqual(len(overdue()), 1)
        for reason, flagged in (("Waiting", True), (": Waiting", True), ("Release manager: freeze ends Monday", False)):
            delivery = self.ok(route, token, {
                "stage": "delivery", "expected_version": delivery["version"], "outcome": "external_wait",
                "wait": {"reason": reason, "trigger": "The freeze ends"}})
            with self.subTest(reason=reason):
                self.assertEqual(bool(overdue()), flagged)
                self.assertEqual(shown()["wait_reason"], reason)
                if flagged:
                    self.assertIn("names no responsible owner or reason", overdue()[0])
        delivery = self.ok(route, token, {"stage": "delivery", "expected_version": delivery["version"],
                                          "outcome": "external_wait", "wait": None})
        self.assertEqual(len(overdue()), 1)
        self.ok(f"/v1/items/{delivery['item_id']}/captain-actions", RUNNER, {
            "captain_id": self.captain["id"], "action": "held", "reason": "Merge after the release"}, 201)
        self.assertEqual(overdue(), [])
        self.assertEqual(shown()["wait_reason"], "Merge after the release")
        self.assertIn("Merge after the release", shown()["next_step"]["summary"])
        # A hold lapses with its Captain, so nobody owns it any more.
        with write_transaction(self.path) as db:
            db.execute("UPDATE captains SET heartbeat_at=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="microseconds"), self.captain["id"]))
        self.assertEqual(len(overdue()), 1)

    def test_steered_check_in_waits_for_required_checks_and_records_the_merge(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        binding = self.steer(binding, "checked_in")["execution"]
        for checks in ("failed", "waiting"):
            waiting = self.observe(binding, checks=checks)
            self.assertEqual((waiting["state"]["stage"], waiting["state"]["status"]),
                             ("delivery", "waiting_for_external"))
            self.assertIsNone(waiting["state"]["ready_revision"])
            self.assertIsNone(waiting["state"]["final_output"])
        ready = self.observe(binding)
        self.assertEqual(ready["state"]["status"], "waiting_for_external")
        self.assertEqual(ready["state"]["ready_revision"], {"head": HEAD, "base": BASE})
        merged = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((merged["state"]["status"], merged["state"]["target"]), ("completed", "checked_in"))
        self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
        self.ok("/v1/writer", token, code=401)

    def test_writer_publishes_and_any_merge_delivers(self):
        binding, token = self.publish("checked_in")
        result = f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result"
        body = {"attempt_id": binding["writer"]["attempt_id"], "stage": "publication",
                "expected_version": binding["version"], "outcome": "succeeded"}
        self.ok(result, token, body, 409)
        self.ok(result, token, dict(body, pr_url="https://github.com/other/r/pull/7"), 409)
        self.assertEqual(self.observe(binding)["version"], binding["version"])
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.assertEqual((binding["state"]["stage"], binding["state"]["status"], binding["writer"]["attempt_id"]),
                         ("delivery", "waiting_for_external", None))
        self.assertEqual(self.observe(binding, draft=True)["state"]["primary_pr"], PR_URL)
        ready = self.observe(binding)
        self.assertEqual((ready["state"]["status"], ready["state"]["ready_revision"]),
                         ("waiting_for_external", {"head": HEAD, "base": BASE}))
        self.assertEqual(self.observe(binding)["version"], ready["version"])
        self.observe(binding, number=8, code=409)
        # A squash merge has a fresh commit and a pushed fix moved the head: GitHub wins.
        self.observe(binding, state="open", merge_method="merge", code=422)
        merged = self.observe(binding, state="closed", merged=True, head_sha=OTHER, merge_commit=MERGE, mergeable=None,
                              merge_method="squash_or_rebase", merged_at="2026-11-24T06:33:57Z")
        self.assertEqual((merged["state"]["status"], merged["state"]["candidate"]), ("completed", OTHER))
        output = merged["state"]["final_output"]
        self.assertEqual((output["merge_commit"], output["merge_method"], output["revision"]["head"]),
                         (MERGE, "squash_or_rebase", OTHER))
        self.assertTrue(output["merged_at"].startswith("2026-11-24T06:33:57"))
        self.ok("/v1/writer", token, code=401)

    def test_delivery_stop_waits_for_the_registered_writer_without_an_attempt(self):
        for action, disposition in (("cancel", "cancelled"), ("close-failure", "failed")):
            with self.subTest(action=action):
                binding, token = self.publish("checked_in")
                binding = self.submit(token, binding, pr_url=PR_URL)
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                writer = binding["writer"]
                self.ok(route + "/writer", RUNNER, {
                    "captain_id": self.captain["id"], "writer_id": writer["id"],
                    "session_id": f"delivery-{action}",
                }, method="PATCH")
                stopping = self.ok(route + "/" + action, OWNER, {
                    "expected_version": binding["version"], "reason": "Stop delivery",
                })
                self.assertEqual((stopping["state"]["status"], stopping["state"]["stopping"]),
                                 ("waiting_for_external", disposition))
                self.assertIsNone(stopping["state"]["final_output"])
                self.assertIsNone(self.ok("/v1/writer/attempt", token, method="POST")["writer"]["attempt_id"])
                self.assertEqual(self.observe(binding)["version"], stopping["version"])
                self.assertEqual(self.observe(binding, state="closed", merged=True, base_ref="other",
                                              merge_commit=MERGE)["version"], stopping["version"])
                self.register(binding["item_id"], binding["id"], replaces=writer["id"],
                              replaced_stopped=True, code=409)
                withdrawal = {"captain_id": self.captain["id"], "writer_id": writer["id"],
                              "reason": "Session stopped; PR effects reconciled"}
                self.ok(route + "/writer/withdraw", RUNNER, withdrawal, 409)
                ended = self.ok(route + "/writer/withdraw", RUNNER, dict(withdrawal, stopped=True))
                self.assertEqual((ended["state"]["stopping"], ended["state"]["pending_output"],
                                  ended["writer"]["state"]), (None, disposition, "ended"))
                closed = self.wait_execution(binding["item_id"], disposition, retry_store_busy=True)
                self.assertEqual(closed["state"]["status"], disposition)
                markdown = self.ok(route + "/report", OWNER)
                self.assertIn("Stop delivery", markdown)
                self.assertIn(PR_URL, markdown)
                self.ok("/v1/writer", token, code=401)

    def test_a_verified_delivery_merge_wins_over_a_pending_stop(self):
        for action in ("cancel", "close-failure"):
            with self.subTest(action=action):
                binding, token = self.publish("checked_in")
                binding = self.submit(token, binding, pr_url=PR_URL)
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                self.ok(route + "/" + action, OWNER, {
                    "expected_version": binding["version"], "reason": "Stop raced with merge",
                })
                merged = self.observe(binding, state="closed", merged=True, merge_commit=MERGE,
                                      merge_method="merge", merged_at="2026-11-24T21:00:00Z")
                self.assertEqual((merged["state"]["status"], merged["state"]["stopping"],
                                  merged["state"]["pending_output"]), ("completed", None, None))
                self.assertEqual(merged["state"]["final_output"]["merge_commit"], MERGE)
                self.assertEqual(merged["state"]["final_output"]["url"], PR_URL)
                self.assertEqual(self.observe(binding, state="closed", merged=True,
                                              merge_commit=MERGE, code=409)["version"], merged["version"])
                self.ok("/v1/writer", token, code=401)

    def test_stopped_delivery_rework_releases_only_its_own_allocation(self):
        other, other_token, _ = self.register(*self.item())
        binding, token = self.publish("checked_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        self.capacity(token, "building")
        route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
        self.ok(route + "/cancel", OWNER, {
            "expected_version": binding["version"], "reason": "Stop local PR rework"})
        withdrawal = {"captain_id": self.captain["id"], "writer_id": binding["writer"]["id"],
                      "reason": "Stopped rework and reconciled effects", "stopped": True}
        ended = self.ok(route + "/writer/withdraw", RUNNER, withdrawal)
        self.assertEqual(ended["state"]["pending_output"], "cancelled")
        # Finalization may advance the execution between withdrawal responses.
        closed = self.wait_execution(binding["item_id"], "cancelled")
        self.assertEqual(closed["state"]["status"], "cancelled")
        replay = self.ok(route + "/writer/withdraw", RUNNER, withdrawal)
        self.assertEqual(replay["state"]["status"], "cancelled")
        self.assertIsNone(replay["state"]["pending_output"])
        for response in (ended, replay):
            self.assertEqual(response["writer"]["id"], binding["writer"]["id"])
            self.assertEqual(response["writer"]["state"], "ended")
            self.assertIsNotNone(response["writer"]["ended_at"])
            self.assertFalse(response["writer"]["building"])
            self.assertIsNone(response["writer"]["handoff_head"])
        capacity = self.ok("/v1/dispatch/settings", OWNER)
        self.assertEqual((capacity["building_writers"], capacity["active_writers"]), (1, 1))
        current = self.ok("/v1/writer", other_token)
        self.assertEqual(current["writer"]["id"], other["writer"]["id"])
        self.assertTrue(current["writer"]["building"])
        self.ok("/v1/writer", token, code=401)

    def test_a_rerun_is_delivered_only_by_the_pr_its_writer_published(self):
        binding, token = self.publish("checked_in")
        self.submit(token, binding, pr_url=PR_URL)
        first = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual(first["state"]["status"], "completed")
        rerun = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/rerun", OWNER,
                        {"expected_version": first["version"], "target": "checked_in"})
        second, token, _ = self.register(binding["item_id"], rerun["id"])
        second = self.submit(token, second, candidate=OTHER)
        second = self.submit(token, second, reviewed_candidate=OTHER)
        # The reconciler still finds the earlier execution's merged PR on the shared item branch.
        before = self.observe(second, state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((before["state"]["stage"], before["state"]["status"], before["state"]["primary_pr"]),
                         ("publication", "running", None))
        result = f"/v1/items/{second['item_id']}/executions/{second['id']}/result"
        self.ok(result, token, {"attempt_id": second["writer"]["attempt_id"], "stage": "publication",
                                "expected_version": before["version"], "outcome": "succeeded",
                                "pr_url": PR_URL}, 409)
        second = self.submit(token, second, pr_url="https://github.com/e/r/pull/8")
        self.observe(second, state="closed", merged=True, merge_commit=MERGE, code=409)
        done = self.observe(second, number=8, state="closed", merged=True, head_sha=OTHER, merge_commit=OTHER)
        self.assertEqual((done["state"]["status"], done["state"]["final_output"]["url"]),
                         ("completed", "https://github.com/e/r/pull/8"))

    def test_registered_nondefault_primary_delivers_rerun_without_reusing_history(self):
        binding, token = self.publish("checked_in", target_branch="main")
        self.submit(token, binding, pr_url=PR_URL)
        first = self.observe(binding, state="closed", merged=True, merge_commit=MERGE)
        rerun = self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/rerun", OWNER,
                        {"expected_version": first["version"], "target": "checked_in"})
        second, token, _ = self.register(binding["item_id"], rerun["id"])
        second = self.submit(token, second, candidate=OTHER)
        second = self.submit(token, second, reviewed_candidate=OTHER)
        historical = self.observe(second, state="closed", merged=True, merge_commit=MERGE)
        current_url = "https://github.com/e/r/pull/8"
        second = self.submit(token, second, pr_url=current_url)
        branch = "topic/follow-up"
        self.observe(second, state="closed", merged=True, merge_commit=MERGE, code=409)
        self.observe(second, number=8, head_ref=branch, head_sha=HEAD, code=409)
        done = self.observe(second, number=8, head_ref=branch, head_sha=OTHER,
                            state="closed", merged=True, merge_commit=OTHER)
        self.assertEqual((done["state"]["status"], done["state"]["final_output"]["url"]),
                         ("completed", current_url))
        self.assertEqual(done["state"]["final_output"]["revision"]["head"], OTHER)
        self.assertEqual(historical["state"]["primary_pr"], None)
        self.ok("/v1/writer", token, code=401)
        with connect(self.path, mode="ro") as db:
            original = json.loads(db.execute("SELECT state_json FROM executions WHERE id=?",
                                            (binding["id"],)).fetchone()[0])
            self.assertEqual(original["final_output"], first["state"]["final_output"])
            writer = db.execute("SELECT ended_at,building FROM writers WHERE id=?",
                                (second["writer"]["id"],)).fetchone()
            self.assertIsNotNone(writer["ended_at"])
            self.assertFalse(writer["building"])
            self.assertEqual(db.execute(
                "SELECT count(*) FROM attempts WHERE execution_id=? AND ended_at IS NULL",
                (second["id"],)).fetchone()[0], 0)
            self.assertGreater(db.execute(
                "SELECT count(*) FROM github_observations WHERE execution_id=? AND pr_url=?",
                (second["id"], PR_URL)).fetchone()[0], 0)

    def test_nondefault_primary_requires_registration_and_current_handoff_head(self):
        binding, token = self.publish("checked_in")
        branch = "codex/topic"
        self.observe(binding, head_ref=branch, code=409)
        self.ok(f"/v1/items/{binding['item_id']}/executions/{binding['id']}/result", token, {
            "attempt_id": binding["writer"]["attempt_id"], "stage": "publication",
            "expected_version": binding["version"], "outcome": "succeeded",
            "pr_url": "https://github.com/other/repo/pull/7"}, 409)
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding, number=8, head_ref=branch, code=409)
        self.observe(binding, head_ref=branch, head_sha=OTHER, code=409)
        self.capacity(token, "building")
        self.capacity(token, "delivering", head=OTHER)
        self.observe(binding, head_ref=branch, state="closed", merged=True, merge_commit=MERGE, code=409)
        done = self.observe(binding, head_ref=branch, head_sha=OTHER, state="closed",
                            merged=True, merge_commit=MERGE)
        self.assertEqual(done["state"]["status"], "completed")

    def test_nondefault_primary_preserves_target_and_merge_evidence_guards(self):
        for fields, code in (
                ({"state": "closed", "merged": True}, 200),
                ({"state": "open", "merged": True, "merge_commit": MERGE}, 200),
                ({"state": "closed", "merged": False, "merge_commit": MERGE}, 200),
                ({"state": "closed", "merged": True, "merge_commit": MERGE, "draft": True}, 409),
                ({"state": "closed", "merged": True, "merge_commit": MERGE, "base_ref": "other"}, 200)):
            with self.subTest(fields=fields):
                binding, token = self.publish("checked_in", target_branch="main")
                self.submit(token, binding, pr_url=PR_URL)
                state = self.observe(binding, head_ref="topic/actual-head", code=code, **fields)["state"]
                self.assertNotEqual(state["status"], "completed")
                self.assertIsNone(state["final_output"])
                self.assertIsNone(self.ok("/v1/writer", token)["writer"]["ended_at"])

    def test_deployment_observations_refresh_flags_without_reopening_delivery(self):
        binding, token = self.publish("checked_in", target_branch="main")
        self.submit(token, binding, pr_url=PR_URL)
        path = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
        pull = {"number": 7, "state": "closed", "merged": True, "draft": False,
                "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD, "base_ref": "main",
                "base_sha": BASE, "merge_commit": MERGE}
        body = {"pr": pull, "target_base": "main",
                "deployment": {"commit": MERGE, "check_name": "deploy", "state": "pending"}}

        def observe(**fields):
            return self.ok(path + "/github-observation", RUNNER,
                           dict(body, observed_at=datetime.now(UTC).isoformat(), **fields))

        # A pending deployment doesn't delay completion or keep a writer alive.
        observe()
        completed = self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]
        self.assertEqual(completed["state"]["status"], "completed")
        self.ok("/v1/writer", token, code=401)
        for state, kinds in (("pending", []), ("failed", ["deployment_failed"]), ("deployed", []), ("pending", [])):
            body["deployment"]["state"] = state
            observe()
            self.assertFalse(observe()["recorded"])
            found = [flag for flag in self.ok("/v1/flags", OWNER)["flags"]
                     if flag["execution_id"] == binding["id"]]
            self.assertEqual([flag["kind"] for flag in found], kinds)
            self.assertTrue(all(MERGE in flag["reason"] for flag in found))
            self.assertEqual(self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"], completed)
            page = self.ok("/v1/operator/executions?kind=closed", OWNER)
            self.assertEqual((page["items"][0]["outcome"], page["items"][0]["delivery"]["merge_commit"]),
                             ("checked_in", MERGE))
            self.assertEqual(page["items"][0]["deployment"]["state"], state)
        # A later commit's pass is recorded with the commit that ended the failure.
        recovered = dict(body["deployment"], state="deployed", recovered_by=OTHER)
        observe(deployment=recovered)
        self.assertFalse([flag for flag in self.ok("/v1/flags", OWNER)["flags"] if flag["execution_id"] == binding["id"]])
        self.assertEqual(self.ok("/v1/operator/executions?kind=closed", OWNER)["items"][0]["deployment"], recovered)
        for invalid in (dict(recovered, state="failed"), dict(recovered, recovered_by=MERGE),
                        dict(recovered, recovered_by="short")):
            self.ok(path + "/github-observation", RUNNER,
                    dict(body, observed_at=datetime.now(UTC).isoformat(), deployment=invalid), 422)
        observe()
        # A delayed older snapshot cannot restore a previous failed state.
        stale = dict(body, deployment=dict(body["deployment"], state="failed"),
                     observed_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat())
        self.ok(path + "/github-observation", RUNNER, stale)
        self.assertFalse([flag for flag in self.ok("/v1/flags", OWNER)["flags"] if flag["execution_id"] == binding["id"]])
        # A closed execution only accepts its own delivered PR, head and merge commit.
        for fields, code in (
            ({"deployment": None}, 409),
            ({"pr": dict(pull, head_sha=OTHER)}, 409),
            ({"pr": dict(pull, number=8)}, 409),
            ({"pr": dict(pull, merge_commit=OTHER),
              "deployment": dict(body["deployment"], commit=OTHER)}, 409),
            ({"pr": dict(pull, merged=False)}, 422),
            ({"pr": dict(pull, base_ref="dev"), "target_base": "dev"}, 409),
        ):
            self.ok(path + "/github-observation", RUNNER,
                    dict(body, observed_at=datetime.now(UTC).isoformat(), **fields), code)
        self.ok("/v1/reconcilers/local/heartbeat", RUNNER, {"deployment_checks": {"repo": None}})
        self.assertFalse([flag for flag in self.ok("/v1/flags", OWNER)["flags"]
                          if flag["execution_id"] == binding["id"]])
        self.assertEqual(self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"], completed)
        self.ok("/v1/reconcilers/local/heartbeat", RUNNER, {"deployment_checks": {"repo": None}})
        self.assertEqual(self.ok("/v1/operator/executions?kind=closed", OWNER)["items"][0]["deployment"]["state"],
                         "disabled")
    def test_a_pr_into_another_base_never_delivers(self):
        binding, token = self.publish("ready_for_check_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        wrong = self.observe(binding, base_ref="dev")
        self.assertEqual((wrong["state"]["status"], wrong["state"]["ready_revision"]), ("waiting_for_external", None))
        self.assertIn("wrong_base", {flag["kind"] for flag in self.ok("/v1/flags", OWNER)["flags"]})
        merged = self.observe(binding, base_ref="dev", state="closed", merged=True, merge_commit=MERGE)
        self.assertEqual((merged["state"]["status"], merged["state"]["final_output"]),
                         ("waiting_for_input", None))
        self.assertIn("merged into a branch other than", merged["state"]["wait"]["reason"])

    def test_ready_head_unblocks_dependents_and_closes_a_ready_target(self):
        binding, token = self.publish("checked_in")
        dependent, dependent_execution = self.pr_item(
            "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "ready_for_check_in"}])
        waiting, dependent_token, _ = self.register(dependent, dependent_execution)
        self.assertIsNone(waiting["writer"]["attempt_id"])
        self.submit(token, binding, pr_url=PR_URL)
        self.assertEqual(self.observe(binding, draft=True)["state"]["status"], "waiting_for_external")
        self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token, method="POST")["writer"]["attempt_id"])
        self.assertEqual(self.observe(binding)["state"]["status"], "waiting_for_external")
        self.assertEqual(self.ok("/v1/writer/attempt", dependent_token, method="POST")["state"]["status"],
                         "running")

        ready, ready_token = self.publish("ready_for_check_in")
        self.submit(ready_token, ready, pr_url=PR_URL)
        self.assertEqual(self.observe(ready)["state"]["status"], "completed")
        self.ok("/v1/writer", ready_token, code=401)

    def test_unknown_mergeability_waits_for_ready_milestone(self):
        for target, ready_status in (
            ("ready_for_check_in", "completed"),
            ("checked_in", "waiting_for_external"),
        ):
            with self.subTest(target=target):
                binding, token = self.publish(target)
                binding = self.submit(token, binding, pr_url=PR_URL)
                waiting = self.observe(binding, mergeable=None)["state"]
                self.assertEqual(waiting["status"], "waiting_for_external")
                self.assertIsNone(waiting["ready_revision"])

                ready = self.observe(binding, mergeable=True)["state"]
                self.assertEqual(ready["status"], ready_status)
                self.assertEqual(ready["ready_revision"], {"head": HEAD, "base": BASE})

    def test_closed_pr_asks_a_captain(self):
        binding, token = self.publish("checked_in")
        binding = self.submit(token, binding, pr_url=PR_URL)
        closed = self.observe(binding, state="closed")
        self.assertEqual((closed["state"]["status"], closed["state"]["wait"]["trigger"]),
                         ("waiting_for_input", "Captain reply"))
        sections = self.ok("/v1/operator/overview", OWNER)["sections"]
        self.assertEqual((sections["needs_you"], sections["waiting_on_checks"]), (0, 1))
        (row,) = self.ok("/v1/operator/executions?kind=open", OWNER)["items"]
        self.assertEqual(row["next_step"]["actor"]["kind"], "captain")

    def test_off_base_merge_strands_unmet_pr_dependencies(self):
        for target, milestone in (("ready_for_check_in", "checked_in"),
                                  ("checked_in", "checked_in"),
                                  ("checked_in", "ready_for_check_in")):
            with self.subTest(target=target, milestone=milestone):
                self.assert_off_base_merge_strands_pr_dependency(target, milestone)

    def assert_off_base_merge_strands_pr_dependency(self, target, milestone):
        replacement, token = self.publish(target)
        self.submit(token, replacement, pr_url=PR_URL)
        ready = self.observe(replacement)
        completed = target == "ready_for_check_in"
        self.assertEqual(ready["state"]["status"], "completed" if completed else "waiting_for_external")
        root, execution_id = self.pr_item("checked_in")
        dependent, _ = self.pr_item("report", dependencies=[
            {"upstream_id": root, "milestone": milestone}])
        waiting, _ = self.pr_item("report", dependencies=[
            {"upstream_id": replacement["item_id"], "milestone": milestone}])

        def open_dependent():
            page = self.ok("/v1/operator/executions?kind=open", OWNER)
            return next(row for row in page["items"] if row["item_id"] == waiting)

        self.assertNotIn("stranded_dependencies", open_dependent())
        merged = self.observe(replacement, base_ref="dev", state="closed", merged=True,
                              merge_commit=MERGE, merged_at="2026-11-24T06:33:57Z",
                              merge_method="squash_or_rebase")
        self.assertEqual(merged["state"]["status"], "completed" if completed else "waiting_for_input")
        edge, = open_dependent()["stranded_dependencies"]
        self.assertEqual((edge["upstream_id"], edge["milestone"]), (replacement["item_id"], milestone))
        self.assertIn("merged into the wrong branch", edge["reason"])

        route = f"/v1/items/{root}/executions/{execution_id}"
        before = self.ok(f"/v1/items/{root}", OWNER)["execution"]
        self.ok(route + "/cancel", OWNER, {
            "expected_version": before["version"], "reason": "Withdraw work",
            "superseded_by": [replacement["item_id"]],
        }, method="POST", code=409)
        self.assertEqual(self.ok(f"/v1/items/{root}", OWNER)["execution"]["version"], before["version"])
        original, = self.ok(f"/v1/items/{dependent}", OWNER)["execution"]["unmet_dependencies"]
        self.assertEqual(original["upstream_id"], root)

    def test_completed_ready_merge_advances_once_and_releases_check_in_dependency(self):
        for head, ancestry in ((HEAD, {}), (OTHER, {"merged_head_ancestor": HEAD})):
            with self.subTest(head=head):
                binding, token = self.publish("ready_for_check_in")
                self.submit(token, binding, pr_url=PR_URL)
                ready = self.observe(binding)
                self.assertEqual(ready["state"]["status"], "completed")
                dependent, execution_id = self.pr_item(
                    "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "checked_in"}])
                waiting, dependent_token, _ = self.register(dependent, execution_id)
                self.assertIsNone(waiting["writer"]["attempt_id"])
                self.assertIn("verified head or a descendant", waiting["unmet_dependencies"][0]["reason"])
                self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token,
                                          method="POST")["writer"]["attempt_id"])
                merge = dict(state="closed", merged=True, head_sha=head, merge_commit=MERGE,
                             merged_at="2026-11-24T06:33:57Z", merge_method="squash_or_rebase", **ancestry)
                incomplete = self.observe(binding, **(merge | {"merged_at": None}))
                self.assertEqual(incomplete["version"], ready["version"])
                page = self.ok("/v1/operator/executions?kind=open", OWNER)
                row = next(row for row in page["items"] if row["item_id"] == dependent)
                self.assertNotIn("stranded_dependencies", row)
                done = self.observe(binding, **merge)
                self.assertEqual((done["state"]["status"], done["version"]),
                                 ("completed", ready["version"] + 1))
                output = done["state"]["final_output"]
                self.assertEqual((output["merge_commit"], output["revision"]["head"]), (MERGE, head))
                self.assertTrue(output["merged_at"].startswith("2026-11-24T06:33:57"))
                self.assertEqual(self.observe(binding, **merge)["version"], done["version"])
                self.ok("/v1/writer", token, code=401)
                eligible = self.ok("/v1/writer/attempt", dependent_token, method="POST")
                self.assertEqual(eligible["state"]["status"], "running")
                with connect(self.path, mode="ro") as db:
                    transitions = db.execute(
                        "SELECT count(*) FROM transition_history WHERE execution_id=? AND event='pr_observed'",
                        (binding["id"],)).fetchone()[0]
                self.assertEqual(transitions, 2)  # Ready completion, then merged enrichment.
                page = self.ok("/v1/operator/executions?kind=closed&outcome=checked_in", OWNER)
                row = next(row for row in page["items"] if row["id"] == binding["id"])
                self.assertEqual(row["delivery"]["merge_commit"], MERGE)

    def test_completed_ready_rejects_other_pr_and_ignores_unverified_merges(self):
        binding, token = self.publish("ready_for_check_in")
        self.submit(token, binding, pr_url=PR_URL)
        ready = self.observe(binding)
        merged = dict(state="closed", merged=True, merge_commit=MERGE, merged_at="2026-11-24T06:33:57Z")
        self.observe(binding, number=8, code=409, **merged)
        for pull in (
                {"state": "closed"},
                dict(merged, head_sha=OTHER),
                dict(merged, head_sha=OTHER, merged_head_ancestor=BASE),
                dict(merged, base_ref="dev"),
                dict(merged, merged_at=None),
                dict(merged, draft=True),
        ):
            with self.subTest(pull=pull):
                unchanged = self.observe(binding, **pull)
                self.assertEqual((unchanged["state"], unchanged["version"]), (ready["state"], ready["version"]))
        draft, token = self.publish("ready_for_check_in", publication_mode="draft")
        self.submit(token, draft, pr_url=PR_URL)
        self.assertEqual(self.observe(draft, draft=True)["state"]["status"], "completed")
        self.observe(draft, code=409, **merged)

    def test_draft_publication_verifies_github_without_releasing_ready_dependencies(self):
        for target in ("ready_for_check_in", "checked_in"):
            with self.subTest(target=target):
                binding, token = self.publish(target, publication_mode="draft", target_branch="main")
                dependent, execution_id = self.pr_item(
                    "report", dependencies=[{"upstream_id": binding["item_id"], "milestone": "ready_for_check_in"}])
                waiting, dependent_token, _ = self.register(dependent, execution_id)
                self.assertIsNone(waiting["writer"]["attempt_id"])
                binding = self.submit(token, binding, pr_url=PR_URL)
                self.assertEqual(binding["state"]["publication_mode"], "draft")
                self.assertIn("open draft", binding["state"]["wait"]["reason"])
                for pull, flag in (({}, "draft_required"), ({"draft": True, "base_ref": "dev"}, "wrong_base")):
                    state = self.observe(binding, **pull)["state"]
                    self.assertEqual(state["status"], "waiting_for_external")
                    self.assertEqual(state["candidate"], HEAD)
                    self.assertIsNone(state["ready_revision"])
                    self.assertIn(flag, {f["kind"] for f in self.ok("/v1/flags", OWNER)["flags"]
                                         if f["item_id"] == binding["item_id"]})
                # Draft-only publication does not wait for ready-only CI or mergeability.
                body = {"observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                        "pr": {"number": 7, "state": "open", "merged": False, "draft": True,
                               "head_ref": item_branch(binding["item_id"]), "head_sha": HEAD,
                               "base_ref": "main", "base_sha": BASE}}
                route = f"/v1/items/{binding['item_id']}/executions/{binding['id']}"
                self.ok(route + "/github-observation", RUNNER, body)
                state = self.ok(f"/v1/items/{binding['item_id']}", OWNER)["execution"]["state"]
                self.assertEqual((state["status"], state["final_output"]["draft"]), ("completed", True))
                self.assertIsNone(state["ready_revision"])
                self.ok("/v1/writer", token, code=401)
                self.assertIsNone(self.ok("/v1/writer/attempt", dependent_token, method="POST")["writer"]["attempt_id"])
                board = self.ok(f"/v1/operator/executions/{binding['id']}/timeline", OWNER)["item"]
                self.assertEqual((board["publication_mode"], board["outcome"]), ("draft", "draft_published"))
                self.assertIsNone(board["delivery"])

    def test_a_draft_push_after_self_review_is_reviewed_before_delivery(self):
        binding, token = self.publish("ready_for_check_in", publication_mode="draft", target_branch="main")
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding)
        # The writer sees its own execution's flags, so a draft_required flag can't stall unseen.
        self.assertIn("draft_required", {flag["kind"] for flag in self.ok("/v1/writer", token)["flags"]})
        state = self.observe(binding, draft=True, head_sha=OTHER)["state"]
        self.assertEqual((state["stage"], state["status"], state["candidate"]), ("self_review", "queued", OTHER))
        self.assertEqual(self.ok("/v1/writer", token)["flags"], [])
        # A replacement writer can pick up the re-review of a draft that is already published.
        binding, token, _ = self.register(binding["item_id"], binding["id"], replaces=binding["writer"]["id"],
                                          replaced_stopped=True)
        binding = self.submit(token, binding, reviewed_candidate=OTHER)
        binding = self.submit(token, binding, pr_url=PR_URL)
        state = self.observe(binding, draft=True, head_sha=OTHER)["state"]
        self.assertEqual((state["status"], state["candidate"], state["final_output"]["draft"]),
                         ("completed", OTHER, True))

    def test_draft_intake_survives_rerun(self):
        item_id, execution_id = self.pr_item("checked_in", publication_mode="draft")
        binding, token, _ = self.register(item_id, execution_id)
        binding = self.submit(token, binding, candidate=HEAD)
        binding = self.submit(token, binding, reviewed_candidate=HEAD)
        binding = self.submit(token, binding, pr_url=PR_URL)
        self.observe(binding, draft=True)
        rerun = self.ok(f"/v1/items/{item_id}/executions/{execution_id}/rerun", OWNER,
                        {"expected_version": self.version(item_id), "target": "checked_in"})
        self.assertEqual(rerun["state"]["publication_mode"], "draft")
        self.ok("/v1/items", OWNER, {"repository_id": "repo", "goal": "No PR", "target": "report",
                                    "publication_mode": "draft"}, 422)


if __name__ == "__main__":
    unittest.main()
