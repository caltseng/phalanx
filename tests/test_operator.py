from datetime import UTC, datetime, timedelta
from enum import StrEnum
import json
import unittest
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from phalanx.transitions import item_branch

from fixtures import OWNER, RUNNER, SharedServerFixture, connect, write_transaction


class Stage(StrEnum):
    DEVELOPMENT = "development"
    SELF_REVIEW = "self_review"
    REPORT_DRAFTING = "report_drafting"
    REPORT_REVIEW = "report_review"
    PUBLICATION = "publication"
    DELIVERY = "delivery"


class Status(StrEnum):
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    WAITING_FOR_EXTERNAL = "waiting_for_external"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class Target(StrEnum):
    REPORT = "report"
    READY = "ready_for_check_in"
    MERGED = "checked_in"


BOARD = "/v1/operator/executions"
EARLY = "2025-01-01T00:00:00.000000+00:00"
LATER = "2025-01-02T00:00:00.000000+00:00"
LATEST = "2025-01-03T00:00:00.000000+00:00"
QUEUED = {"status": "queued", "final_output": None, "target": Target.REPORT, "stage": Stage.REPORT_DRAFTING}
WAITING = {**QUEUED, "status": Status.WAITING_FOR_INPUT, "wait": {"reason": "Choose scope", "trigger": "reply"}}


def identifier(value):
    return f"{value:032x}"


def record(db, execution_id, version, event, details, data, at, attempt=None):
    db.execute("INSERT INTO transition_history VALUES (?, ?, ?, ?, ?, ?, ?)",
               (execution_id, version, attempt, event, json.dumps(details), data, at))


def record_observation(db, item, execution, body):
    """Insert historical provider facts without a Python workflow implementation."""
    at = body.pop("observed_at").isoformat(timespec="microseconds")
    pull = body.get("pr")
    url = f"https://github.com/a/b/pull/{pull['number']}" if pull else ""
    if pull:
        body["pr"] = {**pull, "url": url}
    db.execute("INSERT INTO github_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (execution, url, pull["head_sha"] if pull else "", at, 1, at, at, json.dumps(body)))


def insert(db, number, state=QUEUED):
    item, execution = identifier(number + 100000), identifier(number)
    data = json.dumps(state)
    db.execute("INSERT INTO work_items VALUES (?, 'repo', ?, ?)",
               (item, json.dumps({"goal": f"Work {number}"}), EARLY))
    db.execute(
        """INSERT INTO executions (id, item_id, version, state_json, created_at, updated_at)
           VALUES (?, ?, 1, ?, ?, ?)""", (execution, item, data, EARLY, EARLY))
    record(db, execution, 1, "intake", {}, data, EARLY)


def transition(db, number, version, state, at=LATER, attempt=None):
    execution = identifier(number)
    data = json.dumps(state)
    db.execute("UPDATE executions SET version=?, state_json=?, updated_at=? WHERE id=?",
               (version, data, at, execution))
    record(db, execution, version, "result", {}, data, at, attempt)


class OperatorTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with write_transaction(self.path) as db:
            db.execute("INSERT INTO repositories VALUES ('repo', 'https://github.com/a/b', ?)", (EARLY,))
            for number in [*range(1, 12), 4999, 5000]:
                insert(db, number)
            transition(db, 5000, 2, WAITING)
            transition(db, 5000, 3, WAITING, LATEST)
            for number in [6000, *range(7996, 8000)]:
                insert(db, number, self.closed(number))
            for version in range(2, 5):
                transition(db, 10, version, QUEUED)
            if self._testMethodName == "test_deep_queue_pages_seek_to_cursor":
                for number in range(12, 4999):
                    insert(db, number)
                for number in range(6001, 7996):
                    insert(db, number, self.closed(number))
                for number in range(1000):
                    db.execute("INSERT INTO github_observations VALUES (?, '', '', ?, 1, ?, ?, ?)",
                               (identifier(4901), str(number), EARLY, EARLY, '{"pr": null}'))

    @staticmethod
    def closed(number):
        return {**QUEUED, "status": Status.CANCELLED, "final_output": {
            "reference": f"/v1/items/{identifier(number + 100000)}/executions/{identifier(number)}/report",
            "draft_revision": None}}

    def page(self, url):
        status, body = self.get(url, OWNER)
        self.assertEqual(status, 200, body)
        return body

    def test_briefs_are_detail_only_and_titles_invalidate_polling_without_changing_execution(self):
        item_id, execution_id = identifier(100001), identifier(1)
        criteria = ["<img src=x onerror=alert(1)>", "Complete " + "long requirement " * 200]
        context = ["A plain note\nwith a second line", r"docs\work-items.md",
                   "https://example.com/brief", "javascript:alert(1)"]
        with write_transaction(self.path) as db:
            request = {"goal": "Immutable work goal", "acceptance_criteria": criteria,
                       "context_links": context, "private_result": {"secret": "not projected"}}
            db.execute("UPDATE work_items SET request_json=? WHERE id=?", (json.dumps(request), item_id))
        current = f"/v1/operator/items/{item_id}"
        timeline = f"{BOARD}/{execution_id}/timeline"
        for path in (current, timeline):
            detail = self.page(path)
            self.assertEqual(detail["item"]["acceptance_criteria"], criteria)
            self.assertEqual(detail["item"]["context_links"], context)
            self.assertNotIn("private_result", detail["item"])
            self.assertEqual(self.get(path)[0], 401)
        for row in self.page(BOARD + "?limit=3")["items"]:
            self.assertNotIn("acceptance_criteria", row)
            self.assertNotIn("context_links", row)
        for path in (f"{BOARD}/{identifier(2)}/timeline", f"/v1/operator/items/{identifier(100002)}"):
            empty = self.page(path)["item"]
            self.assertEqual((empty["acceptance_criteria"], empty["context_links"]), ([], []))
        with urlopen(Request(self.url + current, headers={"Authorization": f"Bearer {OWNER}"})) as response:
            validator = response.headers["ETag"]
        before = self.get(f"/v1/items/{item_id}", OWNER)[1]
        title = "Require independent review before auto-merging PRs"
        self.assertEqual(self.request(f"/v1/items/{item_id}/title", OWNER,
                                      {"expected_revision": 0, "title": title},
                                      {"Idempotency-Key": "title"}, method="PUT")[0], 200)
        self.assertEqual(self.request(current, OWNER, headers={"If-None-Match": validator})[0], 200)
        self.assertEqual(self.page(current)["item"]["title"], title)
        self.assertEqual(self.page(timeline)["item"]["title"], title)
        self.assertEqual(self.page(BOARD + "?q=auto-merging")["items"][0]["title"], title)
        self.assertEqual(self.get(f"/v1/items/{item_id}", OWNER)[1], before)
        self.assertEqual(self.request(f"/v1/items/{item_id}/title", OWNER,
                                      {"expected_revision": 1, "title": None},
                                      {"Idempotency-Key": "clear-title"}, method="PUT")[0], 200)
        self.assertEqual(self.page(current)["item"]["title"], "Immutable work goal")

    def test_open_and_closed_pages_during_advancement_and_closure(self):
        first = self.page(BOARD + "?limit=3")
        waiting, queued, _ = first["items"]
        self.assertEqual([row["id"] for row in first["items"]], list(map(identifier, [5000, 1, 2])))
        self.assertEqual((waiting["stage"], waiting["status"]), ("report_drafting", "waiting_for_input"))
        self.assertEqual(waiting["repository_id"], "repo")
        self.assertEqual(waiting["wait_reason"], "Choose scope")
        self.assertEqual(waiting["resume_trigger"], "reply")
        self.assertEqual(waiting["wait_since"], LATER)
        self.assertEqual(waiting["last_advanced_at"], EARLY)
        self.assertEqual(waiting["last_progress_at"], LATEST)
        self.assertGreater(waiting["wait_age_seconds"], 0)
        self.assertIsNone(queued["wait_age_seconds"])

        closed_first = self.page(BOARD + "?kind=closed&limit=2")
        self.assertEqual([row["id"] for row in closed_first["items"]], list(map(identifier, [7999, 7998])))
        with write_transaction(self.path) as db:
            transition(db, 2, 2, {**QUEUED, 'stage': Stage.REPORT_REVIEW})
            db.execute("UPDATE executions SET retry_at=? WHERE id=?", (1700000000000, identifier(2)))
            transition(db, 3, 2, self.closed(3))
            transition(db, 4999, 2, WAITING)
            db.execute("INSERT INTO reports VALUES (?, ?)", (identifier(3), "Cancellation report"))
        later = self.page(f"{BOARD}?limit=3&cursor={first['next_cursor']}")
        self.assertEqual([row["id"] for row in later["items"]], list(map(identifier, [4, 5, 6])))
        refreshed = self.page(BOARD + "?limit=2")
        self.assertEqual([row["id"] for row in refreshed["items"]], list(map(identifier, [4999, 5000])))
        detail = self.page(f"{BOARD}/{identifier(2)}/timeline")
        self.assertEqual(detail["item"]["last_advanced_at"], LATER)
        self.assertEqual(detail["item"]["retry_at_ms"], 1700000000000)
        self.assertEqual(detail["events"][0]["from_stage"], "report_drafting")
        closed_next = self.page(f"{BOARD}?kind=closed&limit=2&cursor={closed_first['next_cursor']}")
        self.assertEqual([row["id"] for row in closed_next["items"]], list(map(identifier, [7997, 7996])))
        newest = self.page(BOARD + "?kind=closed&limit=1")["items"][0]
        self.assertEqual((newest["id"], newest["closed_at"], newest["outcome"], newest["output"]["kind"]),
                         (identifier(3), LATER, "cancelled", "report"))
        self.assertEqual(self.get(newest["output"]["url"], OWNER), (200, "Cancellation report"))
        self.assertIsNone(newest["output_revision"])

        pr = {"url": "https://github.com/example/project/pull/123", "revision": {"head": "head", "base": "base"}}
        ready = {"status": Status.COMPLETED, "final_output": pr, "target": Target.READY, "stage": Stage.DELIVERY}
        merged = {**ready, "final_output": {**pr, "merge_commit": "merge"}, "target": Target.MERGED}
        with write_transaction(self.path) as db:
            transition(db, 7, 2, ready, LATEST)
            transition(db, 8, 2, merged, LATEST)
        results = self.page(BOARD + "?kind=closed&limit=2")["items"]
        self.assertEqual([row["outcome"] for row in results], ["checked_in", "ready_for_check_in"])
        self.assertEqual(results[0]["output"], {"kind": "pr", "url": pr["url"]})
        self.assertEqual([row["output_revision"] for row in results],
                         [{"head": "head", "base": "base"}] * 2)
        self.assertEqual(results[0]["delivery"], {"merged": True, "merge_commit": "merge", "merge_method": None,
                                                  "merged_at": None})
        self.assertIsNone(results[1]["delivery"])

    def test_closed_rerun_preserves_original_enqueue_and_first_attempt(self):
        first_id, rerun_id, item_id = identifier(8), identifier(9008), identifier(100008)
        activated = "2025-01-01T04:00:00.000000+00:00"
        merged_at = "2025-01-02T18:00:00.000000+00:00"
        ready = {**QUEUED, "target": Target.MERGED, "stage": Stage.DEVELOPMENT}
        first_closed = {**ready, "target": Target.READY, "status": Status.COMPLETED, "stage": Stage.DELIVERY,
                        "final_output": {"url": "https://github.com/example/project/pull/455",
                                         "revision": {"head": "before", "base": "base"}}}
        merged = {**ready, "status": Status.COMPLETED, "stage": Stage.DELIVERY, "final_output": {
            "url": "https://github.com/example/project/pull/456", "revision": {"head": "head", "base": "base"},
            "merge_commit": "merge", "merged_at": merged_at,
        }}
        with write_transaction(self.path) as db:
            transition(db, 8, 2, first_closed, at=LATER)
            db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                       ("first-attempt", first_id, Stage.DEVELOPMENT, activated, LATER))
            db.execute(
                """INSERT INTO executions (id, item_id, previous_id, version, state_json, created_at, updated_at)
                   VALUES (?, ?, ?, 1, ?, ?, ?)""",
                (rerun_id, item_id, first_id, json.dumps(ready), LATER, LATER))
            db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                       ("rerun-attempt", rerun_id, Stage.DEVELOPMENT, LATER, LATEST))
        route = f"/v1/operator/items/{item_id}"
        opened = self.page(route)["item"]
        self.assertEqual(opened["active_started_at"], LATER)
        with write_transaction(self.path) as db:
            transition(db, 9008, 2, merged, at=LATEST)
        rerun = self.page(BOARD + "?kind=closed&limit=1")["items"][0]
        self.assertEqual(rerun["id"], rerun_id)
        self.assertEqual((rerun["created_at"], rerun["active_started_at"]), (LATER, LATER))
        self.assertEqual((rerun["item_created_at"], rerun["item_active_started_at"]), (EARLY, activated))
        self.assertEqual((rerun["closed_at"], rerun["delivery"]["merged_at"]), (LATEST, merged_at))

    def test_rows_carry_short_title_full_goal_target_and_created_at(self):
        goal = ("\n  Redesign the operator board for density. Then update DASHBOARD.md and the fixture.\n"
                "Second line with more detail.")
        with write_transaction(self.path) as db:
            db.execute("UPDATE work_items SET request_json=? WHERE id=?",
                       (json.dumps({"goal": goal, "target": "merged"}), identifier(105000)))
        row = self.page(BOARD + "?limit=1")["items"][0]
        self.assertEqual(row["title"], "Redesign the operator board for density.")
        self.assertEqual((row["goal"], row["target"], row["created_at"]), (goal, "report", EARLY))
        self.assertEqual(self.page(f"{BOARD}/{identifier(5000)}/timeline")["item"]["title"], row["title"])
        self.assertEqual(self.page(f"{BOARD}?limit=2")["items"][1]["target"], "report")

    def test_closed_rerun_uses_execution_target_not_original_request(self):
        pr = {"url": "https://github.com/example/project/pull/144", "revision": {"head": "head", "base": "base"}}
        with write_transaction(self.path) as db:
            db.execute("UPDATE work_items SET request_json=? WHERE id=?",
                       (json.dumps({"goal": "Ready-only rerun", "target": "checked_in"}), identifier(100007)))
            transition(db, 7, 2, {"status": Status.COMPLETED, "final_output": pr,
                                  "target": Target.READY, "stage": Stage.DELIVERY}, LATEST)
        row = self.page(BOARD + "?kind=closed&limit=1")["items"][0]
        self.assertEqual((row["id"], row["target"], row["outcome"]),
                         (identifier(7), "ready_for_check_in", "ready_for_check_in"))
        self.assertEqual(self.page(f"{BOARD}/{identifier(7)}/timeline")["item"]["target"],
                         "ready_for_check_in")

    def test_timeline_pages_and_authentication(self):
        route = f"{BOARD}/{identifier(10)}/timeline"
        self.assertEqual(self.get(BOARD)[0], 401)
        self.assertEqual(self.get(route)[0], 401)
        self.assertEqual(self.get(BOARD, RUNNER)[0], 200)
        self.assertEqual(self.get(route, RUNNER)[0], 200)
        self.assertEqual(self.get(f"{BOARD}/{identifier(0)}/timeline", OWNER)[0], 404)
        for query, status in (("cursor=", 400), ("cursor=bogus", 400), ("limit=101", 422), ("limit=0", 422)):
            self.assertEqual(self.get(f"{BOARD}?{query}", OWNER)[0], status)
            self.assertEqual(self.get(f"{route}?{query}", OWNER)[0], status)
        first = self.page(route + "?limit=2")
        self.assertEqual([row["version"] for row in first["events"]], [4, 3])
        with write_transaction(self.path) as db:
            db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, NULL)",
                       ("attempt", identifier(10), QUEUED["stage"], LATEST))
            transition(db, 10, 5, {**QUEUED, "status": Status.RUNNING}, LATEST, "attempt")
        later = self.page(f"{route}?limit=2&cursor={first['next_cursor']}")
        self.assertEqual(later["attempt"], "attempt")
        self.assertEqual(later["item"]["stage_owner"], later["attempt"])
        self.assertEqual([row["version"] for row in later["events"]], [2, 1])
        with write_transaction(self.path) as db:
            db.execute("UPDATE attempts SET ended_at=? WHERE id='attempt'", (LATEST,))
        ended = self.page(route)
        self.assertIsNone(ended["attempt"])
        self.assertIsNone(ended["item"]["stage_owner"])
        self.assertEqual(self.get(f"{BOARD}/{identifier(11)}/timeline?cursor={first['next_cursor']}", OWNER)[0], 400)
        self.assertEqual(self.get(f"{BOARD}?cursor={first['next_cursor']}", OWNER)[0], 400)
        self.assertIsNone(self.page(f"{BOARD}/{identifier(11)}/timeline")["next_cursor"])

    def test_item_deep_link_resolves_current_execution_and_preserves_rerun_links(self):
        item_id, previous_id, current_id = identifier(106000), identifier(6000), identifier(9000)
        route = f"/v1/operator/items/{item_id}"
        self.assertEqual(self.get(route)[0], 401)
        self.assertEqual(self.get("/v1/operator/items/invalid!", OWNER)[0], 422)
        self.assertEqual(self.get(f"/v1/operator/items/{identifier(0)}", OWNER)[0], 404)
        self.assertEqual(self.page(route)["item"]["id"], previous_id)
        with urlopen(Request(self.url + route, headers={"Authorization": f"Bearer {OWNER}"})) as response:
            etag = response.headers["ETag"]
        self.assertEqual(self.request(route, OWNER, headers={"If-None-Match": etag})[0], 304)
        self.assertEqual(self.request(route, headers={"If-None-Match": etag})[0], 401)
        with write_transaction(self.path) as db:
            data = json.dumps(QUEUED)
            db.execute(
                """INSERT INTO executions
                   (id, item_id, previous_id, version, state_json, created_at, updated_at)
                   VALUES (?, ?, ?, 1, ?, ?, ?)""",
                (current_id, item_id, previous_id, data, LATEST, LATEST),
            )
            record(db, current_id, 1, "rerun", {}, data, LATEST)
        status, current = self.get(route, RUNNER)
        self.assertEqual((status, current["item"]["id"]), (200, current_id))
        self.assertEqual(self.request(route, OWNER, headers={"If-None-Match": etag})[0], 200)
        old = self.page(f"{BOARD}/{previous_id}/timeline")
        new = self.page(f"{BOARD}/{current_id}/timeline")
        self.assertEqual((old["previous_execution_id"], old["next_execution_id"]), (None, current_id))
        self.assertEqual((new["previous_execution_id"], new["next_execution_id"]), (previous_id, None))
        self.assertEqual(old["item"]["status"], "cancelled")
        self.assertEqual(new["item"]["status"], "queued")

    def test_backward_result_reasons_correlate_the_recorded_attempt_and_revision(self):
        candidate, head = "a" * 40, "b" * 40
        pr_url = "https://github.com/a/b/pull/42"
        cases = [
            (Stage.SELF_REVIEW, {
                "outcome": "changes_required", "prevalidated_candidate": candidate,
                "local_checks": [{"name": "unit", "outcome": "failed",
                                  "reason": "Timed out after 1800 seconds"},
                                 {"name": "lint", "outcome": "passed"}],
            }, candidate, "changes_required; local check unit failed: "
                         "Timed out after 1800 seconds; at aaaaaaaaaaaa"),
            (Stage.PUBLICATION, {
                "outcome": "changes_required", "issue": "merge_conflict",
                "pull": {"head_sha": head}, "pr_url": pr_url,
            }, head, "changes_required; merge_conflict; at bbbbbbbbbbbb"),
            (Stage.SELF_REVIEW, {
                "outcome": "changes_required", "reviewed_candidate": candidate,
            }, candidate, "changes_required; at aaaaaaaaaaaa"),
        ]
        with write_transaction(self.path) as db:
            insert(db, 9000, {**QUEUED, "target": Target.READY, "stage": cases[0][0]})
            for index, (stage, details, _, _) in enumerate(cases):
                version = 2 * index + 2
                if index:
                    transition(db, 9000, version - 1, {**QUEUED, "target": Target.READY, "stage": stage})
                attempt = f"result-attempt-{index}"
                db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                           (attempt, identifier(9000), stage, EARLY, LATER))
                transition(db, 9000, version, {**QUEUED, "target": Target.READY, "stage": Stage.DEVELOPMENT},
                           attempt=attempt)
                db.execute("UPDATE transition_history SET details_json=? WHERE execution_id=? AND version=?",
                           (json.dumps(details), identifier(9000), version))
        route = f"{BOARD}/{identifier(9000)}/timeline"
        page = self.page(route + "?limit=2")
        self.assertEqual((page["item"]["item_id"], page["item"]["id"]),
                         (identifier(109000), identifier(9000)))
        events = page["events"]
        while page["next_cursor"]:
            page = self.page(f"{route}?limit=2&cursor={page['next_cursor']}")
            events.extend(page["events"])
        for index, (stage, _, sha, reason) in enumerate(cases):
            event = next(row for row in events if row["version"] == 2 * index + 2)
            self.assertEqual((event["from_stage"], event["stage"]), (stage, "development"))
            self.assertEqual(event["attempt_id"], f"result-attempt-{index}")
            self.assertEqual((event["candidate"], event["reason"]), (sha, reason))
            self.assertEqual(event["pr_url"], pr_url if index == 1 else None)
            self.assertNotIn("details", event)

    def test_forward_results_preserve_persisted_wait_and_explicit_reasons(self):
        wait_reason = "Waiting for required checks on " + "a" * 40
        explicit_reason = "Writer recorded why publication must wait"
        with write_transaction(self.path) as db:
            insert(db, 9000, {**QUEUED, "target": Target.READY, "stage": Stage.SELF_REVIEW})
            for version, stage, reason in (
                (2, Stage.DELIVERY, None),
                (3, Stage.PUBLICATION, explicit_reason),
            ):
                state = {**QUEUED, "status": Status.WAITING_FOR_EXTERNAL, "target": Target.READY, "stage": stage,
                         "wait": {"reason": wait_reason, "trigger": "recheck"}}
                transition(db, 9000, version, state)
                details = {"outcome": "succeeded", "candidate": "a" * 40, "reason": reason}
                db.execute("UPDATE transition_history SET details_json=? WHERE execution_id=? AND version=?",
                           (json.dumps(details), identifier(9000), version))
        events = self.page(f"{BOARD}/{identifier(9000)}/timeline")["events"]
        self.assertEqual((events[0]["from_stage"], events[0]["stage"]),
                         ("delivery", "publication"))
        self.assertEqual(events[0]["reason"], explicit_reason)
        self.assertEqual((events[1]["from_stage"], events[1]["stage"]),
                         ("self_review", "delivery"))
        self.assertEqual(events[1]["reason"], wait_reason)

    def test_result_reasons_are_bounded_redacted_and_only_use_cause_fields(self):
        candidate = "c" * 40
        secrets = ["ghp_" + "x" * 36, "github_pat_" + "y" * 60, "bearer-value",
                   "two word secret", "lease-value", "api-value", "runner-value", "json-value"]
        cause = (f"token={secrets[0]} {secrets[1]} Authorization: Bearer {secrets[2]} "
                 f'password="{secrets[3]}" lease: {secrets[4]} api_key={secrets[5]} '
                 f'PHALANX_RUNNER_TOKEN={secrets[6]} "access_token": "{secrets[7]}"')
        details = {
            "outcome": "failed", "candidate": candidate, "failure_reason": "Push rejected: " + cause,
            "local_checks": [{"name": "unit", "outcome": "failed", "reason": cause}],
            "goal": "PRIVATE TASK BODY", "report_markdown": "PRIVATE REPORT",
            "review_notes": "PRIVATE REVIEW", "question": {"prompt": "PRIVATE QUESTION"},
            "credentials": {"token": "PRIVATE CREDENTIAL"}, "lease_token": "PRIVATE LEASE",
        }
        with write_transaction(self.path) as db:
            insert(db, 9000, {**QUEUED, "target": Target.READY, "stage": Stage.SELF_REVIEW})
            for version in (2, 3):
                transition(db, 9000, version, {**QUEUED, "target": Target.READY, "stage": Stage.DEVELOPMENT})
                db.execute("UPDATE transition_history SET details_json=? WHERE execution_id=? AND version=?",
                           (json.dumps(details), identifier(9000), version))
                details["failure_reason"] = "Push rejected: " + cause + " " + "failure " * 200
                details["local_checks"] *= 50
        events = self.page(f"{BOARD}/{identifier(9000)}/timeline")["events"]
        for event in events[:2]:
            reason = event["reason"]
            self.assertTrue(reason.startswith("failed; local check unit failed: "))
            self.assertIn("[redacted]", reason)
            self.assertLessEqual(len(reason), 400)
            self.assertTrue(reason.endswith("; at cccccccccccc"))
            for secret in secrets + ["PRIVATE"]:
                self.assertNotIn(secret, reason)
            self.assertIn("; Push rejected: [redacted]", reason)


    def test_timeline_exposes_prerequisite_blockers_and_clears_after_steering(self):
        upstream = identifier(100001)
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Follow the upstream report", "target": "report",
            "dependencies": [{"upstream_id": upstream, "milestone": "report"}],
        })
        self.assertEqual(status, 201, item)
        execution = item["execution"]
        route = f"{BOARD}/{execution['id']}/timeline"
        blocked = self.page(route)
        self.assertEqual(blocked["item"]["status"], "queued")
        self.assertEqual(blocked["item"]["blocked_prerequisite_count"], 1)
        self.assertEqual(blocked["item"]["blocked_by"], [upstream])
        listed = [row for row in self.page(f"{BOARD}?kind=open&limit=100")["items"] if row["id"] == execution["id"]]
        self.assertEqual([row["blocked_by"] for row in listed], [[upstream]])
        self.assertEqual(blocked["item"]["wait_reason"], "Waiting for Work 1 to store its report")
        self.assertEqual([row["wait_reason"] for row in listed], ["Waiting for Work 1 to store its report"])
        self.assertEqual(listed[0]["dependencies"], [{
            "item_id": upstream, "title": "Work 1", "milestone": "report", "phrase": "to store its report",
            "reason": "Waiting for prerequisite milestone report",
            "chain": [{"item_id": upstream, "title": "Work 1", "pr_url": None}],
        }])
        self.assertEqual(blocked["item"]["next_step"]["actor"]["kind"], "prerequisite")
        self.assertEqual(blocked["item"]["next_step"]["actor"]["url"], f"/operator/items/{upstream}")
        self.assertEqual(blocked["item"]["next_action"],
                         "Once the prerequisites reach their milestones, a Captain starts this item")
        self.assertIn(f"Waiting on dependency {upstream}", blocked["item"]["pickup"]["reason"])
        self.assertEqual(blocked["prerequisites"], [{
            "item_id": upstream, "title": "Work 1", "milestone": "report",
            "reason": "Waiting for prerequisite milestone report",
        }])
        code, changed = self.request(
            f"/v1/items/{item['id']}/executions/{execution['id']}", OWNER,
            {"expected_version": execution["version"], "dependencies": []}, method="PATCH")
        self.assertEqual(code, 200, changed)
        ready = self.page(route)
        self.assertEqual(ready["item"]["blocked_prerequisite_count"], 0)
        self.assertEqual(ready["item"]["blocked_by"], [])
        self.assertEqual(ready["item"]["wait_reason"], "No live active Captain with pickup authority")
        self.assertEqual(ready["item"]["next_action"], "The owner starts a Captain, or an existing Captain checks in")
        self.assertEqual(ready["item"]["next_step"]["actor"]["kind"], "owner")
        self.assertEqual(ready["prerequisites"], [])


def observe(db, execution, version, stage, pull, **details):
    state = {**QUEUED, "target": Target.READY, "stage": stage}
    data = json.dumps(state)
    db.execute("UPDATE executions SET version=?, state_json=? WHERE id=?", (version, data, execution))
    details = {"pr_url": "https://github.com/a/b/pull/5", "pull": pull, **details}
    record(db, execution, version, "pr_observation", details, data, LATER)
    item = db.execute("SELECT item_id FROM executions WHERE id=?", (execution,)).fetchone()[0]
    record_observation(db, item, execution, dict(
        observed_at=datetime.fromisoformat(LATER) + timedelta(seconds=version),
        target_base="main",
        pr={**pull, "head_ref": item_branch(item), "base_ref": "main", "base_sha": "f" * 40},
        checks=details.get("gate_result", {}).get("state"),
        duplicate_count=len(details["duplicate_numbers"]) if "duplicate_numbers" in details else None,
    ))


class DashboardTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/a/b.git"})[0], 200)
        code, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Ship it", "target": "ready_for_check_in", "label": "wave-1"})
        self.assertEqual(code, 201, item)
        self.execution = item["execution"]["id"]
        with write_transaction(self.path) as db:
            pull = {"number": 5, "state": "open", "draft": True, "merged": False, "head_sha": "a" * 40}
            observe(db, self.execution, 2, Stage.SELF_REVIEW, pull,
                    gate_result={"state": "satisfied", "reasons": []}, duplicate_numbers=[6])
            observe(db, self.execution, 3, Stage.DEVELOPMENT, pull)
            observe(db, self.execution, 4, Stage.SELF_REVIEW, pull,
                    gate_result={"state": "satisfied", "reasons": []}, duplicate_numbers=[6])
        code, notes = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Write notes", "target": "report"})
        self.assertEqual(code, 201, notes)

    def page(self, url, status=200):
        code, body = self.get(url, OWNER)
        self.assertEqual(code, status, body)
        return body

    def row(self, url):
        return next(row for row in self.page(url)["items"] if row["id"] == self.execution)

    def test_summary_pr_facts_and_revision_rounds(self):
        unknown = next(row for row in self.page(BOARD)["items"] if row["id"] != self.execution)
        self.assertIsNone(unknown["pr"])
        self.assertIsNone(unknown["duplicate_count"])
        row = self.row(BOARD)
        self.assertEqual((row["label"], row["target"], row["revision_round"], row["duplicate_count"]),
                         ("wave-1", "ready_for_check_in", 2, 1))
        self.assertEqual(row["pr"], {
            "url": "https://github.com/a/b/pull/5", "number": 5, "state": "open", "draft": True,
            "head_sha": "a" * 40, "head_ci": "satisfied", "additions": None, "deletions": None,
        })
        pull = {"number": 5, "state": "open", "draft": False, "merged": False, "head_sha": "b" * 40,
                "additions": 10, "deletions": 2}
        with write_transaction(self.path) as db:
            observe(db, self.execution, 5, Stage.DEVELOPMENT, pull)
        row = self.row(BOARD)
        self.assertEqual((row["revision_round"], row["duplicate_count"]), (3, None))
        self.assertEqual((row["pr"]["head_sha"], row["pr"]["head_ci"], row["pr"]["draft"],
                          row["pr"]["additions"], row["pr"]["deletions"]), ("b" * 40, None, False, 10, 2))
        rollup = self.page("/v1/operator/groups/wave-1")["rollup"]
        self.assertEqual((rollup["additions"], rollup["deletions"], rollup["size_unknown_count"]), (10, 2, 0))
        with write_transaction(self.path) as db:
            record_observation(db, row["item_id"], self.execution, dict(
                observed_at=datetime.fromisoformat(LATER) + timedelta(seconds=1),
                target_base="main",
                pr={**pull, "head_sha": "a" * 40, "head_ref": item_branch(row["item_id"]),
                    "base_ref": "main", "base_sha": "f" * 40},
            ))
        self.assertEqual(self.row(BOARD)["pr"]["head_sha"], "b" * 40)
        with write_transaction(self.path) as db:
            item = row["item_id"]
            record_observation(db, item, self.execution, dict(
                observed_at=datetime.fromisoformat(LATEST),
            ))
        # A writer's transition-history PR claim must never substitute for reconciler facts.
        unknown = self.row(BOARD)
        self.assertIsNone(unknown["pr"])
        self.assertIsNone(unknown["duplicate_count"])

    def test_draft_completion_outcome_is_consistent_across_dashboard_reads(self):
        draft = {"url": "https://github.com/a/b/pull/5", "revision": {"head": "a" * 40, "base": "b" * 40},
                 "draft": True}
        completed = {"status": Status.COMPLETED, "final_output": draft, "target": Target.READY,
                     "stage": Stage.DELIVERY}
        with write_transaction(self.path) as db:
            transition(db, int(self.execution, 16), 5, completed, datetime.now(UTC).isoformat())
        with connect(self.path, mode="ro") as db:
            self.assertEqual(db.execute("SELECT outcome FROM executions WHERE id=?",
                                        (self.execution,)).fetchone()[0], "draft_published")
        self.assertEqual(self.row(BOARD + "?kind=closed")["outcome"], "draft_published")
        filtered = self.page(BOARD + "?kind=closed&outcome=draft_published")["items"]
        self.assertEqual([row["id"] for row in filtered], [self.execution])
        overview = self.page("/v1/operator/overview")
        self.assertEqual(overview["closed_24h"]["draft_published"], 1)
        self.assertEqual(overview["closed_24h"]["ready_for_check_in"], 0)
        self.assertEqual(overview["sections"]["delivered_24h"], 1)
        group = self.page("/v1/operator/groups/wave-1")
        self.assertEqual(group["rollup"]["outcomes"]["draft_published"], 1)
        self.assertEqual(group["rollup"]["outcomes"]["ready_for_check_in"], 0)
        self.assertEqual(group["items"][0]["outcome"], "draft_published")

    def test_closed_views_page_open_ready_handoffs_separately_from_history(self):
        closed = BOARD + "?kind=closed"
        awaiting = closed + "&closed_view=awaiting_merge"
        recent = closed + "&closed_view=recent"
        revision = {"head": "a" * 40, "base": "b" * 40}

        def ready(number):
            url = f"https://github.com/a/b/pull/{number}"
            return {"status": Status.COMPLETED, "target": Target.READY, "stage": Stage.DELIVERY,
                    "primary_pr": url, "final_output": {"url": url, "revision": revision}}

        def observation(db, number, state, *, observed_number=None, merged=False, at=LATER):
            record_observation(db, identifier(number + 100000), identifier(number), {
                "observed_at": datetime.fromisoformat(at),
                "pr": {"number": observed_number or number, "state": state,
                       "merged": merged, "draft": False, "head_sha": revision["head"]},
            })

        with write_transaction(self.path) as db:
            for number in range(10, 17):
                state = ready(number)
                if number == 16:
                    state["final_output"]["draft"] = True
                insert(db, number, state)
            observation(db, 10, "open")
            observation(db, 11, "open")
            observation(db, 12, "closed")
            observation(db, 13, "open", observed_number=99)
            observation(db, 15, "closed", merged=True)
            observation(db, 16, "open")

        first = self.page(awaiting + "&limit=1")
        self.assertEqual([(row["id"], row["output"]["url"]) for row in first["items"]],
                         [(identifier(11), ready(11)["primary_pr"])])
        cursor = first["next_cursor"]
        self.assertIsNotNone(cursor)
        second = self.page(awaiting + "&limit=1&cursor=" + cursor)
        self.assertEqual([row["id"] for row in second["items"]], [identifier(10)])
        self.assertIsNone(second["next_cursor"])
        self.page(recent + "&cursor=" + cursor, status=400)
        self.page(BOARD + "?closed_view=recent", status=400)
        recent_rows = self.page(recent)["items"]
        self.assertEqual([row["id"] for row in recent_rows], [identifier(i) for i in range(16, 11, -1)])
        self.assertEqual([row["outcome"] for row in recent_rows],
                         ["draft_published"] + ["ready_for_check_in"] * 4)
        self.assertEqual(len(self.page(closed)["items"]), 7)

        completed = ready(11)
        completed["final_output"].update(merge_commit="c" * 40, merged_at=LATEST)
        with write_transaction(self.path) as db:
            observation(db, 11, "closed", merged=True, at=LATEST)
            transition(db, 11, 2, completed, LATEST)
        self.assertEqual([row["id"] for row in self.page(awaiting)["items"]], [identifier(10)])
        merged = self.page(recent)["items"][0]
        self.assertEqual((merged["id"], merged["outcome"], merged["delivery"]["merge_commit"]),
                         (identifier(11), "checked_in", "c" * 40))

    def test_conditional_reads_are_authenticated_scoped_and_invalidated_by_writes(self):
        routes = (BOARD, "/v1/operator/overview", "/v1/operator/groups/wave-1",
                  f"/v1/operator/items/{self.row(BOARD)['item_id']}")
        for route in routes:
            with self.subTest(route=route):
                with urlopen(Request(self.url + route, headers={"Authorization": f"Bearer {OWNER}"})) as response:
                    token = response.headers["ETag"]
                    self.assertEqual(response.headers["Cache-Control"], "private, no-cache")
                self.assertEqual(self.request(route, OWNER, headers={"If-None-Match": token}), (304, ""))
                self.assertEqual(self.request(route, headers={"If-None-Match": token})[0], 401)
                self.assertEqual(self.request(BOARD + "?label=wave-1", OWNER,
                                              headers={"If-None-Match": token})[0], 200)
                with write_transaction(self.path) as db:
                    db.execute("UPDATE dispatch_settings SET paused = NOT paused")
                self.assertEqual(self.request(route, OWNER, headers={"If-None-Match": token})[0], 200)
        self.assertEqual(self.request(BOARD + "?cursor=bogus", OWNER,
                                      headers={"If-None-Match": "*"})[0], 400)
        self.assertEqual(self.request("/v1/operator/groups/missing", OWNER,
                                      headers={"If-None-Match": "*"})[0], 404)

    def test_bundled_first_pages_keep_list_bodies_validators_and_cursors(self):
        with write_transaction(self.path) as db:
            for number in (10, 11):
                insert(db, number, {"status": Status.COMPLETED, "target": Target.READY,
                                    "stage": Stage.DELIVERY, "final_output": {
                                        "url": f"https://github.com/a/b/pull/{number}",
                                        "revision": {"head": "a" * 40, "base": "b" * 40},
                                        "draft": True,
                                    }})
        queries = {"open": "limit=1&kind=open&repository=repo",
                   "awaiting": "limit=1&kind=closed&closed_view=awaiting_merge&repository=repo",
                   "closed": "limit=1&kind=closed&closed_view=recent&repository=repo"}
        route = "/v1/operator/execution-pages?"
        headers = {"Authorization": f"Bearer {OWNER}"}

        def batch(params):
            with urlopen(Request(self.url + route + urlencode(params), headers=headers)) as response:
                self.assertEqual(response.headers.get_content_type(), "application/x-ndjson")
                return [json.loads(line) for line in response]

        first = batch(queries)
        self.assertEqual([part["section"] for part in first], list(queries))
        self.assertEqual(self.get(route + urlencode(queries))[0], 401)
        tags = {}
        for part in first:
            section = part["section"]
            path = BOARD + "?" + queries[section]
            self.assertEqual(part["status"], 200)
            with urlopen(Request(self.url + path, headers=headers)) as response:
                self.assertEqual(part["body"], json.load(response))
                self.assertEqual(part["etag"], response.headers["ETag"])
            tags[section + "_etag"] = part["etag"]
            if cursor := part["body"]["next_cursor"]:
                next_page = self.page(path + "&" + urlencode({"cursor": cursor}))
                self.assertTrue(next_page["items"])
                self.assertNotIn(next_page["items"][0]["id"], {row["id"] for row in part["body"]["items"]})
        self.assertTrue(first[0]["body"]["next_cursor"])
        self.assertTrue(first[2]["body"]["next_cursor"])
        self.assertEqual(batch(queries | tags), [
            {"section": section, "status": 304, "etag": tags[section + "_etag"]}
            for section in queries
        ])

        mixed = batch(queries | tags | {
            "awaiting": queries["awaiting"] + "&cursor=bogus",
            "closed_etag": first[0]["etag"],
        })
        self.assertEqual([part["status"] for part in mixed], [304, 422, 200])
        self.assertEqual(mixed[2], first[2])


    def test_overview_lists_captainless_pickup_beyond_current_page(self):
        overview = "/v1/operator/overview"
        links = "/v1/operator/pickup-links"
        expected = {row["id"]: row["item_id"] for row in self.page(BOARD)["items"]}
        self.assertEqual(len(self.page(BOARD + "?limit=1")["items"]), 1)
        self.assertEqual(self.page(overview)["captainless_pickup"], 2)
        first = self.page(links + "?limit=1")
        second = self.page(links + "?limit=1&cursor=" + first["next_cursor"])
        self.assertEqual((len(first["flags"]), len(second["flags"])), (1, 1))
        self.assertIsNone(second["next_cursor"])
        waiting = first["flags"] + second["flags"]
        self.assertEqual({row["execution_id"]: row["item_id"] for row in waiting}, expected)
        self.assertEqual({row["reason"] for row in waiting}, {"No live active Captain with pickup authority"})
        flags = self.page("/v1/flags")["flags"]
        self.assertIn("no_live_captain", {flag["kind"] for flag in flags})
        self.assertNotIn("pickup_blocked", {flag["kind"] for flag in flags})

        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET retry_at=? WHERE id=?",
                       (int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000), self.execution))
        self.assertEqual(self.page(overview)["captainless_pickup"], 1)
        self.assertEqual([row["execution_id"] for row in self.page(links)["flags"]],
                         [next(execution for execution in expected if execution != self.execution)])
        status, captain = self.request("/v1/captains", RUNNER, {
            "session_ref": "captainless-pickup", "charter_revision": "one",
            "pickup": {"repositories": {"repo": None}, "runtime": "native"},
        })
        self.assertEqual(status, 201, captain)
        self.assertEqual(self.page(overview)["captainless_pickup"], 0)
        self.assertEqual(self.page(links), {"flags": [], "next_cursor": None})
        self.assertNotIn("no_live_captain", {flag["kind"] for flag in self.page("/v1/flags")["flags"]})

    def test_open_rows_always_say_why_without_capacity_inference(self):
        for row in self.page(BOARD)["items"]:
            self.assertTrue(row["wait_reason"] or row["next_action"], row)
            self.assertEqual(row["wait_reason"], "No live active Captain with pickup authority")
            self.assertEqual(row["next_action"], "The owner starts a Captain, or an existing Captain checks in")
            self.assertEqual(row["next_step"]["action"], row["next_action"])
            self.assertIsNotNone(row["next_step"]["since"])
            self.assertIsNone(row["dispatch"])
        overview = self.page("/v1/operator/overview")
        self.assertEqual(overview["sections"]["queued"], 2)
        self.assertEqual(overview["dispatch"], {"paused": False, "paused_scopes": []})
        self.assertNotIn("slots", overview)
        self.assertNotIn("runners", overview)
        self.assertIsNotNone(overview["oldest_queued_age_seconds"])

        from fixtures import claim_stage

        queued_rows = self.page(BOARD)["items"]
        selected = next(row for row in queued_rows if row["id"] != self.execution)
        claim_stage(self, selected["item_id"], "x" * 32, "runner-a")
        rows = self.page(BOARD)["items"]
        running = next(row for row in rows if row["status"] == "running")
        self.assertEqual(running["next_action"], "A Captain confirms the writer session or starts it again")
        self.assertEqual(running["next_step"]["actor"]["kind"], "captain")
        self.assertIn("Native writer launch unconfirmed", running["wait_reason"])
        self.assertIn("fresh full native inventory", running["resume_trigger"])
        queued = next(row for row in rows if row["id"] == self.execution)
        self.assertRegex(queued["wait_reason"],
                         r"^Captain \w+ \(unknown runtime\): pickup scope/readiness is uninitialized$")
        self.assertEqual(queued["next_action"], "A Captain reports its repository readiness")
        overview = self.page("/v1/operator/overview")
        self.assertEqual((overview["sections"]["running"], overview["sections"]["queued"]), (1, 1))
        self.page("/v1/operator/runners", 404)
        self.assertNotIn("runner-a", json.dumps(self.page(BOARD)))
        with write_transaction(self.path) as db:
            db.execute("UPDATE dispatch_settings SET paused=1")
        queued = self.row(BOARD)
        self.assertEqual(queued["wait_reason"], "Dispatch is paused")
        self.assertEqual(self.page("/v1/operator/overview")["dispatch"], {"paused": True, "paused_scopes": []})

    def test_filters_labels_and_groups(self):
        self.assertEqual([row["id"] for row in self.page(BOARD + "?label=wave-1")["items"]], [self.execution])
        self.assertEqual(len(self.page(BOARD + "?repository=repo&status=queued")["items"]), 2)
        self.assertEqual([row["title"] for row in self.page(BOARD + "?q=notes")["items"]], ["Write notes"])
        self.assertEqual(self.page(BOARD + "?stage=publication")["items"], [])
        self.assertEqual([row["id"] for row in self.page(BOARD + "?stage=self_review")["items"]], [self.execution])
        self.assertEqual(self.page(BOARD + "?repository=missing")["items"], [])
        self.assertEqual(self.page(BOARD + "?status=running")["items"], [])
        for query in ("5", "%235", self.execution, "https%3A%2F%2Fgithub.com%2Fa%2Fb%2Fpull%2F5"):
            self.assertEqual([row["id"] for row in self.page(BOARD + "?q=" + query)["items"]], [self.execution])
        first = self.page(BOARD + "?repository=repo&limit=1")
        self.assertIsNotNone(first["next_cursor"])
        self.page(f"{BOARD}?limit=1&cursor={first['next_cursor']}", 400)
        self.assertEqual(len(self.page(f"{BOARD}?repository=repo&limit=1&cursor={first['next_cursor']}")["items"]), 1)
        for query in ("outcome=failed", "closed_after=2025-01-01T00:00:00Z", "status=cancelled",
                      "kind=closed&status=queued"):
            self.page(f"{BOARD}?{query}", 400)
        self.page(BOARD + "?label=bad%20label", 422)

        group = self.page("/v1/operator/groups/wave-1")
        self.assertEqual((group["rollup"]["items"], group["rollup"]["open"], group["rollup"]["size_unknown_count"]),
                         (1, 1, 1))
        self.assertEqual([row["id"] for row in group["items"]], [self.execution])
        self.page("/v1/operator/groups/wave-2", 404)
        item_id = group["items"][0]["item_id"]
        status, steered = self.request(f"/v1/items/{item_id}/executions/{self.execution}", OWNER,
                                       {"expected_version": group["items"][0]["version"], "label": "wave-2"},
                                       method="PATCH")
        self.assertEqual(status, 200, steered)
        moved = self.page("/v1/operator/groups/wave-2")
        self.assertEqual(moved["rollup"]["items"], 1)
        self.page("/v1/operator/groups/wave-1", 404)
        with write_transaction(self.path) as db:
            transition(db, int(self.execution, 16), moved["items"][0]["version"] + 1,
                       {**QUEUED, "status": Status.CANCELLED,
                        "final_output": {"draft_revision": None, "reference": "/v1/report"}})
        closed = self.page(BOARD + "?kind=closed&label=wave-2&outcome=cancelled&closed_after=2025-01-01T12:00:00Z")
        self.assertEqual([row["id"] for row in closed["items"]], [self.execution])
        self.assertEqual([row["id"] for row in self.page(BOARD + "?kind=closed&outcome=cancelled")["items"]],
                         [self.execution])
        self.assertEqual(self.page(BOARD + "?kind=closed&outcome=failed")["items"], [])
        self.assertEqual(self.page(BOARD + "?kind=closed&closed_after=2025-01-03T00:00:00Z")["items"], [])
        rollup = self.page("/v1/operator/groups/wave-2")["rollup"]
        self.assertEqual((rollup["open"], rollup["outcomes"]["cancelled"]), (0, 1))

    def test_group_rollup_is_bounded_to_its_item_page(self):
        with write_transaction(self.path) as db:
            for number in range(20, 25):
                insert(db, number)
                db.execute("UPDATE work_items SET request_json=json_set(request_json, '$.label', 'wave-1') "
                           "WHERE id=?", (identifier(number + 100000),))
            transition(db, 23, 2, {**QUEUED, "status": Status.CANCELLED,
                                   "final_output": {"draft_revision": None, "reference": "/v1/report"}})
        cursor = None
        seen = set()
        totals = {"items": 0, "open": 0, "cancelled": 0}
        while True:
            url = "/v1/operator/groups/wave-1?limit=2"
            group = self.page(url + ("&cursor=" + cursor if cursor else ""))
            rollup = group["rollup"]
            self.assertEqual(rollup["scope"], "page")
            self.assertEqual(rollup["items"], len(group["items"]))
            self.assertLessEqual(rollup["items"], 2)
            for row in group["items"]:
                self.assertNotIn(row["id"], seen)
                seen.add(row["id"])
            totals["items"] += rollup["items"]
            totals["open"] += rollup["open"]
            totals["cancelled"] += rollup["outcomes"]["cancelled"]
            cursor = group["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(totals, {"items": 6, "open": 5, "cancelled": 1})
