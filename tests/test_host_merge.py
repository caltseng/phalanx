"""Host-side merges: real server authority and gates, synthetic GitHub."""

from datetime import UTC, datetime
from hashlib import sha256
import json
import unittest
from unittest import mock

from phalanx import host_merge, publication, shift
from phalanx.api_client import APIClient, APIError
from phalanx.transitions import item_branch

from fixtures import OWNER, RUNNER, run_cli
from shift_fixtures import ShiftFixture

HEAD, OTHER, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
URL = "https://github.com/e/r/pull/7"
ROUTE = "/v1/merge-authorizations"


class FakeGitHub:
    """The GitHub reads and the one write a host merge makes."""

    def __init__(self, branch):
        self.merges, self.failure = [], None
        self.commit = {"oid": HEAD, "message": "Change", "statusCheckRollup": {"state": "SUCCESS"}}
        self.pull = {
            "state": "OPEN", "isDraft": False, "isCrossRepository": False, "headRefName": branch, "headRefOid": HEAD,
            "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
            "viewerCanMergeAsAdmin": False, "autoMergeRequest": None, "mergeQueueEntry": None, "mergedBy": None,
            "mergeCommit": None, "commits": {"nodes": [{"commit": self.commit}]},
            "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}

    def land(self, by="host"):
        self.pull.update(state="MERGED", mergedBy={"login": by}, mergeCommit={"oid": MERGE})

    def __call__(self, *args, body=None):
        if args[:2] == ("api", "graphql"):
            return json.dumps({"data": {"viewer": {"login": "host"}, "repository": {
                "squashMergeAllowed": True, "mergeCommitAllowed": True, "rebaseMergeAllowed": True,
                "pullRequest": self.pull}}})
        if args[:4] != ("api", "--method", "PUT", "repos/e/r/pulls/7/merge"):
            raise AssertionError(f"unexpected GitHub call {args}")
        self.merges.append(body)
        if self.failure:
            failure, self.failure = self.failure, None
            failure()
        self.land()
        return json.dumps({"merged": True, "sha": MERGE})


class HostMergeTest(ShiftFixture, unittest.TestCase):
    def prepare_repository(self, root):
        return super().prepare_repository(root)[0], "https://github.com/e/r.git"

    def setUp(self):
        super().setUp()
        self.captain = shift.start(self.api, self.charter, "chat-1", config=self.config)["captain"]["id"]
        item = self.item(target="checked_in")
        self.item_id = item["id"]
        self.route = f"/v1/items/{self.item_id}/executions/{item['execution']['id']}"
        token = "w" * 43
        binding = self.api(self.route + "/writer", body={
            "expected_version": item["execution"]["version"], "captain_id": self.captain, "runtime": "codex",
            "nonce": "n" * 22, "token_digest": sha256(token.encode()).hexdigest()})
        self.writer_id = binding["writer"]["id"]
        self.api(self.route + "/writer", method="PATCH", body={
            "captain_id": self.captain, "writer_id": self.writer_id, "session_id": "s-1"})
        self.writer = APIClient(self.url, token).call
        for fields in ({"candidate": HEAD}, {"reviewed_candidate": HEAD}, {"pr_url": URL}):
            self.result(outcome="succeeded", **fields)
        self.gh = FakeGitHub(item_branch(self.item_id))

    def result(self, **fields):
        binding = self.writer("/v1/writer")
        return self.writer(self.route + "/result", body={
            "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
            "expected_version": binding["version"], **fields})

    def head_call(self, command, **fields):
        return self.writer(f"/v1/writer/{command}", body={
            "expected_version": self.writer("/v1/writer")["version"], "pr_url": URL, "head": HEAD, **fields})

    def review(self, verdict="APPROVE"):
        self.head_call("review", reviewer_type="agent", reviewer_id="reviewer", independent=True, verdict=verdict,
                       scope="All", source=f"Review {verdict}")

    def owner(self, path, body=None, code=200):
        status, response = self.request(path, OWNER, body)
        self.assertEqual(status, code, response)
        return response

    def hand_off(self, captain):
        status, receipt = self.request("/v1/handoffs", OWNER, {
            "destination_captain_id": captain, "item_ids": [self.item_id]}, key="handoff")
        self.assertEqual(status, 200, receipt)

    def allow(self, **scope):
        return self.owner(ROUTE, scope or {"item_id": self.item_id})

    def requested(self):
        """A reviewed delivery that the owner allowed and the writer asked the host to merge."""
        self.review()
        self.allow()
        return self.head_call("merge-request")

    def merge(self):
        return host_merge.merge(self.api, self.config, self.captain, self.item_id, gh=self.gh)

    def actions(self, captain=None):
        return shift.wake(self.api, self.charter, captain or self.captain, config=self.config)["required_merge_actions"]

    def merges_recorded(self):
        return [event["details"] for event in self.owner(self.route + "/timeline") if event["event"] == "host_merge"]

    def test_the_owner_is_asked_once_and_the_host_merges_the_exact_head_once(self):
        self.review()
        request = self.head_call("merge-request")
        self.assertEqual(self.head_call("merge-request")["id"], request["id"])
        flags = [flag for flag in self.owner("/v1/flags")["flags"] if flag["kind"] == "host_merge_authorization"]
        self.assertEqual([(flag["item_id"], flag["notify_owner"]) for flag in flags], [(self.item_id, True)])
        wake = shift.wake(self.api, self.charter, self.captain, config=self.config)
        self.assertEqual((wake["required_merge_actions"], wake["required_flag_actions"]), ([], []))
        self.assertEqual(self.merge()["outcome"], "needs_owner")

        grant = self.allow()
        self.assertEqual([row["item_id"] for row in self.actions()], [self.item_id])
        result = self.merge()
        self.assertEqual((result["outcome"], result["merge_commit"]), ("merged", MERGE))
        self.assertEqual(self.gh.merges, [{"sha": HEAD, "merge_method": "squash"}])
        self.assertEqual(self.merge()["outcome"], "nothing_pending")
        self.assertEqual(len(self.gh.merges), 1)
        record, = self.merges_recorded()
        self.assertEqual((record["authorization_id"], record["authorized_by"], record["head"], record["merge_commit"]),
                         (grant["id"], "owner", HEAD, MERGE))
        self.assertEqual(self.writer("/v1/writer")["merge_request"]["status"], "merged")
        self.assertFalse([flag for flag in self.owner("/v1/flags")["flags"]
                          if flag["kind"] == "host_merge_authorization"])

    def test_only_the_owner_can_allow_or_withdraw(self):
        self.review()
        token = "w" * 43
        for credential in (RUNNER, token, None):
            for path, body in ((ROUTE, {"item_id": self.item_id}), (ROUTE, {"runtime": "codex"}),
                               (ROUTE + "/withdraw", {"id": "x"})):
                with self.subTest(path=path, body=body, owner=credential):
                    self.assertIn(self.request(path, credential, body)[0], (401, 403))
        self.assertEqual(self.api(ROUTE)["authorizations"], [])
        for body in ({}, {"runtime": "codex", "item_id": self.item_id}, {"runtime": ""}, {"everything": True}):
            self.owner(ROUTE, body, 422)
        self.owner(ROUTE, {"repository_id": "absent"}, 404)

    def test_standing_choices_are_listed_and_withdrawal_stops_the_next_merge(self):
        self.review()
        self.head_call("merge-request")
        for scope in ({"repository_id": "repo"}, {"runtime": "codex"}):
            with self.subTest(scope=scope):
                grant = self.allow(**scope)
                self.assertEqual(self.allow(**scope)["id"], grant["id"])
                self.assertEqual(len(self.actions()), 1)
                withdrawn = self.owner(ROUTE + "/withdraw", {"id": grant["id"]})
                self.assertEqual((withdrawn["granted_by"], withdrawn["withdrawn_by"]), ("owner", "owner"))
                self.assertEqual(self.merge()["outcome"], "needs_owner")
        self.allow(repository_id="other")
        self.allow(runtime="another")
        self.assertEqual(self.merge()["outcome"], "needs_owner")
        self.assertEqual(self.gh.merges, [])

    def test_each_failed_or_unknown_github_gate_refuses(self):
        self.requested()
        page = {"pageInfo": {"hasNextPage": True}, "nodes": []}
        thread = {"pageInfo": {"hasNextPage": False}, "nodes": [{"isResolved": False}]}
        rejected = {"pageInfo": {"hasNextPage": False}, "nodes": [{"state": "CHANGES_REQUESTED"}]}
        for change, reason in (
            ({"headRefOid": OTHER}, "the PR head is"), ({"isDraft": True}, "not open and ready"),
            ({"baseRefName": "release"}, "targets release"), ({"headRefName": "other"}, "item's branch"),
            ({"reviewDecision": "REVIEW_REQUIRED"}, "REVIEW_REQUIRED"), ({"reviewThreads": page}, "more review feedback"),
            ({"reviewThreads": thread}, "thread is unresolved"), ({"latestOpinionatedReviews": rejected}, "requested changes"),
            ({"autoMergeRequest": {"enabledAt": "now"}}, "auto-merge"), ({"mergeQueueEntry": {"id": "1"}}, "merge queue"),
            ({"viewerCanMergeAsAdmin": True}, "bypass branch protection"), ({"mergeStateStatus": "BLOCKED"}, "BLOCKED"),
            ({"mergeStateStatus": "BEHIND"}, "BEHIND"),
            ({"mergeable": "CONFLICTING"}, "CONFLICTING"),
        ):
            with self.subTest(change=change):
                before = dict(self.gh.pull)
                self.gh.pull.update(change)
                result = self.merge()
                self.gh.pull = before
                self.assertEqual(result["outcome"], "refused", result)
                self.assertIn(reason, result["reason"])
                self.assertIn(reason, self.writer("/v1/writer")["merge_request"]["reason"])
                self.head_call("merge-request")
        for rollup in (None, {"state": "PENDING"}, {"state": "FAILURE"}):
            with self.subTest(rollup=rollup):
                self.gh.commit["statusCheckRollup"] = rollup
                self.assertIn("checks are", self.merge()["reason"])
                self.head_call("merge-request")
        self.gh.commit["statusCheckRollup"] = {"state": "SUCCESS"}
        self.assertEqual(self.gh.merges, [])

    def test_phalanx_gates_are_read_again_right_before_the_merge(self):
        self.requested()
        read = self.gh

        def then(change):
            # The change lands after GitHub's gates pass and before the host claims the request.
            def gh(*args, **options):
                reply = read(*args, **options)
                if args[:2] == ("api", "graphql"):
                    change()
                return reply
            return gh

        self.gh = then(lambda: self.review("CHANGES_REQUIRED"))
        self.assertIn("No recorded independent APPROVE", self.merge()["reason"])
        with self.assertRaisesRegex(APIError, "No recorded independent APPROVE"):
            self.head_call("merge-request")
        self.head_call("review", reviewer_type="agent", reviewer_id="reviewer", independent=True, verdict="APPROVE",
                       scope="All", source="Second review")
        self.head_call("merge-request")
        grant = self.api(ROUTE)["authorizations"][0]["id"]
        self.gh = then(lambda: self.owner(ROUTE + "/withdraw", {"id": grant}))
        self.assertIn("has not authorized", self.merge()["reason"])
        self.allow()
        self.head_call("merge-request")
        self.gh = then(lambda: self.result(outcome="external_wait",
                                           wait={"reason": "Owner: hold", "trigger": "released"}))
        self.assertIn("without a hold", self.merge()["reason"])
        self.assertEqual(read.merges, [])

    def test_a_lost_reply_is_reconciled_without_a_second_merge(self):
        self.requested()

        def landed_but_lost():
            self.gh.land()
            raise publication.PublicationUnavailable("gh api failed: connection reset")

        self.gh.failure = landed_but_lost
        self.assertEqual(self.merge()["outcome"], "merged")
        self.assertEqual((len(self.gh.merges), len(self.merges_recorded())), (1, 1))

    def test_an_unrecorded_merge_is_recorded_on_the_next_wake(self):
        self.requested()
        call, lost = self.api, [True]

        def api(route, **options):
            if lost and (options.get("body") or {}).get("outcome") == "merged":
                lost.clear()
                raise APIError("connection reset")
            return call(route, **options)

        self.api = api
        self.assertEqual(self.merge()["outcome"], "retry")
        # The writer can end before the host records its merge.
        self.api(self.route + "/writer/withdraw", body={
            "captain_id": self.captain, "writer_id": self.writer_id, "reason": "stopped", "stopped": True})
        self.assertEqual(len(self.actions()), 1)
        self.assertEqual(self.merge()["outcome"], "merged")
        self.assertEqual((len(self.gh.merges), len(self.merges_recorded())), (1, 1))

    def test_a_merge_recorded_during_a_cancellation_keeps_the_owners_reason(self):
        self.requested()

        def landed_then_cancelled():
            self.gh.land()
            version = self.owner(f"/v1/items/{self.item_id}")["execution"]["version"]
            self.owner(self.route + "/cancel", {"expected_version": version, "reason": "Owner says stop"})

        self.gh.failure = landed_then_cancelled
        self.assertEqual(self.merge()["outcome"], "merged")
        binding = self.writer("/v1/writer")
        self.writer(self.route + "/stop-confirmed", body={
            "expected_version": binding["version"], "stage": binding["state"]["stage"],
            "attempt_id": binding["writer"]["attempt_id"]})
        stopped, = [event for event in self.owner(self.route + "/timeline") if event["event"] == "stop_confirmed"]
        self.assertEqual(stopped["details"]["reason"], "Owner says stop")
        self.assertNotIn("merge_commit", stopped["details"])

    def test_a_merge_is_recorded_after_the_execution_completed(self):
        self.requested()

        def observed():
            self.gh.land()
            merged = datetime.now(UTC).isoformat()
            self.api(self.route + "/github-observation", body={
                "observed_at": merged, "target_base": "main", "pr": {
                    "number": 7, "state": "closed", "merged": True, "draft": False, "mergeable": None,
                    "head_ref": item_branch(self.item_id), "head_sha": HEAD, "base_ref": "main", "base_sha": BASE,
                    "merge_commit": MERGE, "merged_at": merged, "merge_method": "squash_or_rebase"}})

        self.gh.failure = observed
        self.assertEqual(self.merge()["outcome"], "merged")
        self.assertEqual(self.owner(f"/v1/items/{self.item_id}")["execution"]["state"]["status"], "completed")
        self.assertEqual([record["merge_commit"] for record in self.merges_recorded()], [MERGE])

    def test_an_outage_keeps_the_request_and_github_refusals_answer_it(self):
        self.requested()

        def fail(error):
            def failure():
                raise error
            return failure

        self.gh.failure = fail(publication.PublicationUnavailable("gh api failed: timeout"))
        self.assertEqual(self.merge()["outcome"], "retry")
        self.gh.failure = fail(publication._gh_failure("api", "gh: Head branch was modified (HTTP 409)"))
        self.assertEqual(self.merge()["outcome"], "refused")
        self.assertEqual(self.merge()["outcome"], "nothing_pending")
        self.assertEqual(self.merges_recorded(), [])

    def test_an_ended_captain_leaves_the_request_for_the_next_one(self):
        self.requested()
        shift.heartbeat(self.api, self.charter, self.captain, state="ended")
        result = self.merge()
        self.assertEqual((result["outcome"], self.gh.merges), ("retry", []))
        self.assertIn("An ended Captain cannot merge", result["reason"])
        self.assertIn("on-shift Captain", result["retry_trigger"])
        request, = self.api(ROUTE)["requests"]
        self.assertEqual(request["status"], "requested")

    def test_only_the_captain_the_owner_handed_the_item_to_merges(self):
        self.requested()
        source = self.captain
        self.captain = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]
        self.assertEqual(len(self.actions(source)), 1)
        self.hand_off(self.captain)
        self.assertEqual((self.actions(source), len(self.actions())), ([], 1))
        result = host_merge.merge(self.api, self.config, source, self.item_id, gh=self.gh)
        self.assertEqual((result["outcome"], self.gh.merges), ("retry", []))
        self.assertIn("The owner handed this item to Captain " + self.captain, result["reason"])
        self.assertEqual(self.merge()["outcome"], "merged")
        self.assertEqual(len(self.gh.merges), 1)

    def test_a_merge_no_responsible_machine_can_run_is_flagged(self):
        def flags():
            return [flag for flag in self.owner("/v1/flags")["flags"] if flag["kind"] == "host_merge_unconfigured"]

        self.requested()
        self.assertEqual(flags(), [])
        unconfigured = {**self.config, "repositories": {}}
        destination = shift.start(self.api, self.charter, "chat-2", config=unconfigured)["captain"]["id"]
        self.assertEqual(flags(), [])  # The first Captain can still run it.
        self.hand_off(destination)
        flag, = flags()
        self.assertEqual((flag["item_id"], flag["notify_owner"]), (self.item_id, False))
        self.assertIn(f"repository repo is not configured in a writable workspace on the machine of Captain {destination}",
                      flag["reason"])
        self.assertEqual(self.api(ROUTE)["requests"][0]["captain_ids"], [])
        # Configuring the repository there clears it, and that Captain's wake lists the merge.
        self.assertEqual(len(self.actions(destination)), 1)
        self.assertEqual(flags(), [])

    def test_a_landed_merge_is_recorded_by_the_captain_that_sent_it_after_a_handoff(self):
        self.requested()
        destination = shift.start(self.api, self.charter, "chat-2", config=self.config)["captain"]["id"]

        def landed_then_handed_off():
            self.gh.land()
            self.hand_off(destination)
            raise publication.PublicationUnavailable("gh api failed: connection reset")

        self.gh.failure = landed_then_handed_off
        self.assertEqual(self.merge()["outcome"], "merged")
        self.assertEqual((len(self.gh.merges), len(self.merges_recorded())), (1, 1))

    def test_someone_elses_merge_is_never_recorded_as_the_hosts(self):
        self.requested()
        self.gh.land(by="somebody")
        self.assertIn("not by this request", self.merge()["reason"])
        self.assertEqual((self.gh.merges, self.merges_recorded()), ([], []))

    def test_the_owner_cli_allows_lists_and_withdraws(self):
        with mock.patch.dict("os.environ", {"PHALANX_OWNER_TOKEN": OWNER}):
            def merge(*arguments):
                result = run_cli(["--api-url", self.url, "merge", *arguments])
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            grant = merge("allow", "--item", self.item_id)
            self.assertEqual((grant["scope"], grant["subject"], grant["head"]), ("pull_request", URL, HEAD))
            self.assertEqual(merge("list")["authorizations"][0]["id"], grant["id"])
            self.assertEqual(merge("withdraw", grant["id"])["withdrawn_by"], "owner")


if __name__ == "__main__":
    unittest.main()
