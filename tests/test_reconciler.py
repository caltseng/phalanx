from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from phalanx.api_client import APIClient, APIError, ExecutionPaginationError, iter_executions
from phalanx.flag_actions import review_flag
from phalanx.flaky import WINDOW, Ledger, flag_kind
from phalanx.local_checks import run_check
from phalanx.github import DEPLOYMENT_WINDOW, CommitChecks, GitHubClient, GitHubError, HTTPResponse
from phalanx.github_checks import CheckCollection
from phalanx.issue_closure import delivered_issue_snapshot
from phalanx.reconciler import RECOVERY_CHECKS, RECOVERY_COMMITS, Reconciler, ReconcilerError
from phalanx.reconciler_status import PassReceipt, holder_description, read_receipt, reconcile_status
from phalanx.validation import GateResult, GateState
from phalanx.file_lock import try_file_lock
from phalanx.transitions import item_branch

from fixtures import (
    OWNER, RUNNER, WAIT_SECONDS, SharedServerFixture, claim_stage, connect, digest, git, global_git_config,
    initialize, write_transaction,
)
from reconciler_fixtures import BASE, FakeGitHub, pull_request


HEAD, OTHER = "a" * 40, "c" * 40


class ObservationRouteTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "git@github.com:Example/Repo.git"})[0], 200)
        code, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Update tests",
            "target": "ready_for_check_in", "target_branch": "main"})
        self.assertEqual(code, 201, item)
        self.head_ref = item_branch(item["id"])
        self.item = f"/v1/items/{item['id']}"
        self.execution = f"{self.item}/executions/{item['execution']['id']}"
        assignment = claim_stage(self, item["id"], "w" * 32)
        claim = assignment["execution"]
        self.assertEqual(self.request(self.execution + "/result", "w" * 32, {
            "attempt_id": assignment["attempt_id"], "stage": "development",
            "expected_version": claim["version"], "outcome": "succeeded", "candidate": HEAD,
        })[0], 200)
        self.start = datetime.now(UTC) - timedelta(hours=1)
        self.post = f"{self.execution}/github-observation"

    def body(self, minute, **fields):
        if "pr" in fields:
            fields.setdefault("target_base", "main")
        return {"observed_at": (self.start + timedelta(minutes=minute)).isoformat(), **fields}

    def pull(self, **fields):
        return {"number": 7, "state": "open", "merged": False, "draft": False, "head_ref": self.head_ref,
                "head_sha": HEAD, "base_ref": "main", "base_sha": BASE, **fields}

    def flags(self):
        code, result = self.get("/v1/flags", OWNER)
        self.assertEqual(code, 200, result)
        return {flag["kind"]: flag for flag in result["flags"]
                if flag["execution_id"] == self.execution.rsplit("/", 1)[1]
                and flag["kind"] != "observation_stale"}

    def stamp(self, minute):
        return (self.start + timedelta(minutes=minute)).isoformat(timespec="microseconds")

    def test_records_each_fact_once_and_shows_it_in_the_timelines(self):
        body = self.body(1, pr=self.pull())
        self.assertEqual(self.request(self.post, OWNER, body)[0], 403)
        self.assertEqual(self.request(self.post, RUNNER, body),
                         (200, {"recorded": True, "local_checks_recorded": False}))
        repeat = self.body(2, pr=self.pull())
        self.assertEqual(self.request(self.post, RUNNER, repeat)[1]["recorded"], False)
        for invalid, status in (
            (self.body(3, pr=self.pull(head_ref="feature")), 409),
            (self.body(120, pr=self.pull()), 409),
            (self.body(3, pr=self.pull(), merged_branch=True), 422),
            (self.body(3, feedback=["review"]), 422),
        ):
            self.assertEqual(self.request(self.post, RUNNER, invalid)[0], status, invalid)
        checks = f"{self.execution}/local-checks"
        self.assertEqual(self.request(checks, OWNER, {"head": HEAD})[0], 403)
        self.assertEqual(self.request(checks, RUNNER, {"head": OTHER})[0], 409)
        self.assertEqual(self.request(checks, RUNNER, {"head": HEAD}), (200, {"recorded": True}))
        self.assertEqual(self.request(checks, RUNNER, {"head": HEAD, "failures": ["late"]}),
                         (200, {"recorded": False}))
        self.assertTrue(self.request(self.post, RUNNER, repeat)[1]["local_checks_recorded"])

        status, events = self.request(f"{self.execution}/timeline", RUNNER)
        self.assertEqual(status, 200)
        observed = [event for event in events if event["event"] == "github_observation"]
        self.assertEqual([event["details"]["pr"]["url"] for event in observed],
                         ["https://github.com/Example/Repo/pull/7"])
        checked, = [event for event in events if event["event"] == "local_checks"]
        self.assertEqual(checked["details"], {"head": HEAD, "failures": []})
        self.assertEqual(observed[0]["details"]["last_observed_at"], datetime.fromisoformat(
            repeat["observed_at"]).isoformat(timespec="microseconds"))
        execution_id = self.execution.rsplit("/", 1)[1]
        status, page = self.request(f"/v1/operator/executions/{execution_id}/timeline", OWNER)
        self.assertEqual(status, 200)
        reasons = [event["reason"] for event in page["events"]]
        self.assertIn(f"Observed https://github.com/Example/Repo/pull/7 open at {HEAD}", reasons)
        self.assertIn(f"Local checks passed on {HEAD}", reasons)

    def test_flags_follow_the_latest_observation(self):
        self.request(self.post, RUNNER, self.body(
            1, pr=self.pull(mergeable=False), checks="failed", check_reasons=["build failed"],
            feedback=["alice: fix"]))
        self.assertEqual(set(self.flags()), {"merge_conflict", "checks_failed", "review_feedback"})
        status, body = self.request("/v1/flags", OWNER)
        self.assertEqual(status, 200)
        self.assertLessEqual({"merge_conflict", "observation_stale"},
                             {flag["kind"] for flag in body["flags"]})
        self.request(self.post, RUNNER, self.body(3, pr=self.pull(state="closed")))
        self.assertEqual(set(self.flags()), {"pr_closed"})
        self.request(self.post, RUNNER, self.body(4, pr=self.pull(state="closed", merged=True)))
        self.assertEqual(self.flags(), {})
        execution_id = self.execution.rsplit("/", 1)[1]
        status, timeline = self.request(f"/v1/operator/executions/{execution_id}/timeline", OWNER)
        self.assertEqual((status, timeline["item"]["pr"]["state"]), (200, "merged"))
        self.request(self.post, RUNNER, self.body(5, merged_branch=True))
        self.assertEqual(set(self.flags()), {"unpublished_branch_merged"})

    def test_blockers_on_a_superseded_head_do_not_outlive_the_recorded_candidate(self):
        # #154: GitHub was last seen at the old conflicting head while the writer had already
        # pushed and recorded its resolution, HEAD, as the candidate.
        self.request(self.post, RUNNER, self.body(
            1, pr=self.pull(head_sha=OTHER, mergeable=False), checks="failed", check_reasons=["build failed"],
            feedback=["alice: fix"]))
        self.request(f"{self.execution}/local-checks", RUNNER, {"head": OTHER, "failures": ["lint: failed"]})
        flags = self.flags()
        # The writer records the new head with its next result, so the drift itself needs nobody.
        self.assertEqual(set(flags), {"review_feedback"})
        self.request(self.post, RUNNER, self.body(2, pr=self.pull(mergeable=False)))
        self.assertEqual(set(self.flags()), {"merge_conflict"})
        self.request(f"{self.execution}/local-checks", RUNNER,
                     {"head": HEAD, "failures": ["lint: Exited with status 1\n\ntail"]})
        flags = self.flags()
        self.assertEqual(flags["pre_pr_checks_failed"]["reason"],
                         f"Local checks failed on {HEAD}: lint: Exited with status 1 "
                         f"(last observed {self.stamp(2)})")
        with connect(self.path, mode="ro") as db:
            checked_at, = db.execute(
                "SELECT checked_at FROM local_check_results WHERE head_sha=?", (HEAD,)).fetchone()
        self.assertEqual(flags["pre_pr_checks_failed"]["first_seen"], checked_at)

    def test_late_local_checks_never_revive_an_older_snapshot(self):
        self.request(self.post, RUNNER, self.body(1, pr=self.pull(head_sha=OTHER, mergeable=False)))
        self.request(self.post, RUNNER, self.body(2, pr=self.pull(state="closed")))
        self.request(f"{self.execution}/local-checks", RUNNER, {"head": OTHER, "failures": ["lint: failed"]})
        self.assertEqual(set(self.flags()), {"pr_closed"})


    def test_an_old_observation_is_flagged_stale(self):
        self.request(self.post, RUNNER, self.body(1, pr=self.pull(mergeable=False)))
        code, result = self.get("/v1/flags", OWNER)
        self.assertEqual(code, 200, result)
        flags = {flag["kind"]: flag for flag in result["flags"]
                 if flag["execution_id"] == self.execution.rsplit("/", 1)[1]}
        self.assertEqual(set(flags), {"merge_conflict", "observation_stale"})
        self.assertTrue(flags["merge_conflict"]["reason"].endswith(f"(last observed {self.stamp(1)})"))
        self.assertEqual(flags["observation_stale"]["first_seen"], self.stamp(16))
        self.request(self.post, RUNNER, self.body(59, pr=self.pull(mergeable=False)))
        self.assertNotIn("observation_stale", {
            flag["kind"] for flag in self.get("/v1/flags", OWNER)[1]["flags"]})

    def test_flags_each_reconciler_that_goes_quiet(self):
        self.assertEqual(self.request("/v1/reconcilers/dead/heartbeat", RUNNER, {})[0], 200)
        with write_transaction(self.path) as db:
            db.execute("UPDATE reconciler_heartbeats SET last_seen=?", (self.stamp(0),))
        self.assertEqual(self.request("/v1/reconcilers/live/heartbeat", RUNNER, {})[0], 200)
        code, result = self.get("/v1/flags", OWNER)
        self.assertEqual(code, 200, result)
        flag, = [flag for flag in result["flags"] if flag["kind"] == "reconciler_stale"]
        self.assertEqual(flag["first_seen"], self.stamp(15))
        self.assertIn("Reconciler dead ", flag["reason"])

    def test_heartbeat_is_runner_only(self):
        self.assertEqual(self.request("/v1/reconcilers/local/heartbeat", OWNER, {})[0], 403)
        status, body = self.request("/v1/reconcilers/local/heartbeat", RUNNER, {})
        self.assertEqual((status, body["runner_id"]), (200, "local"))

    def test_batched_discovery_is_runner_only_and_matches_ten_empty_repository_pages(self):
        repos = ["repo"] + [f"repo{i}" for i in range(1, 10)]
        for repo in repos[1:]:
            self.assertEqual(self.request("/v1/repositories", OWNER, {
                "id": repo, "remote": f"https://github.com/example/{repo}"})[0], 200)
        route = "/v1/issue-closure-discovery"
        query = "?" + "&".join(f"repository_id={repo}" for repo in repos)
        self.assertEqual(self.get(route + query, OWNER)[0], 403)
        for invalid in ("", "?repository_id=repo&repository_id=repo", query + "&repository_id=extra",
                        "?repository_id=bad%2Fid"):
            self.assertEqual(self.get(route + invalid, RUNNER)[0], 422)
        legacy = {}
        for repo in repos:
            status, page = self.get(f"/v1/repositories/{repo}/issue-closures", RUNNER)
            self.assertEqual(status, 200, page)
            legacy[repo] = page
        self.assertEqual(self.get(route + query, RUNNER), (200, legacy))


class APITest(unittest.TestCase):
    def test_date_bounded_search_can_cross_empty_cursor_pages(self):
        def api(path):
            query = parse_qs(urlsplit(path).query)
            page = int(query.get("cursor", ["0"])[0])
            return {"items": ["candidate"] if page == 100 else [],
                    "next_cursor": str(page + 1) if page < 100 else None}

        with self.assertRaisesRegex(ExecutionPaginationError, "100-page reconciliation bound"):
            list(iter_executions(api, "closed"))
        self.assertEqual(list(iter_executions(api, "closed", page_limit=None,
                                             closed_after="2026-01-01T00:00:00+00:00")),
                         ["candidate"])

    def test_a_dropped_connection_is_an_api_error(self):
        api = APIClient("http://localhost:1", "token")
        for error in (ConnectionResetError("reset"), RemoteDisconnected("closed"), IncompleteRead(b"")):
            with self.subTest(error=error), patch.object(api.opener, "open", side_effect=error), \
                    self.assertRaisesRegex(APIError, "Phalanx API unavailable"):
                api.call("/v1/flags")


class FakeAPI:
    def __init__(self, executions, remotes, closed=()):
        self.executions = executions
        self.closed = closed
        self.remotes = remotes
        self.posts = []
        self.calls = []
        self.flags = []
        self.checked = False
        self.local_checks = []
        self.heartbeats = []

    def call(self, path, body=None):
        self.calls.append(path)
        if path == "/v1/repositories":
            return [{"id": repo, "remote": remote} for repo, remote in self.remotes.items()]
        if path.startswith("/v1/operator/deployment-candidates?"):
            raise APIError("Not found", status=404)
        if path.startswith("/v1/operator/executions?"):
            rows = self.closed if "kind=closed" in path else self.executions
            if "outcome=ready_for_check_in" in path:
                rows = [row for row in rows if row.get("outcome") == "ready_for_check_in"]
            if "pending_ready_pr=true" in path:
                rows = [row for row in rows if row.get("outcome") == "ready_for_check_in"
                        and row.get("primary_pr_url")]
            if "pending_terminal_pr=true" in path:
                rows = [row for row in rows if row.get("outcome") in ("cancelled", "failed")
                        and row.get("primary_pr_url")]
            return {"items": list(rows), "next_cursor": None}
        if path.startswith("/v1/issue-closure-discovery?"):
            return {repo: {"items": [], "next_cursor": None}
                    for repo in parse_qs(urlsplit(path).query)["repository_id"]}
        if path.endswith("/issue-closures"):
            return {"items": [], "next_cursor": None}
        if path.endswith("/heartbeat"):
            self.heartbeats.append(body)
            return {}
        if path == "/v1/flags":
            return {"flags": self.flags}
        if path.endswith("/github-observation"):
            self.posts.append((path.split("/")[3], body))
            return {"recorded": True, "local_checks_recorded": self.checked}
        if path.endswith("/local-checks"):
            self.local_checks.append(body)
            return {"recorded": True}
        raise AssertionError(f"Unexpected API call: {path}")


def execution(item_id, repo="repo", primary=None):
    return {"id": uuid4().hex, "item_id": item_id, "repository_id": repo, "primary_pr_url": primary,
            "target": "ready_for_check_in", "target_branch": None, "publication_mode": "ready",
            "closed_at": datetime.now(UTC).isoformat()}


class ClosedReadyReconcilerTest(SharedServerFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_delivery_trailers_accept_observed_footer_shapes_only(self):
        scope = "Phalanx-Full-Delivery: example/repo#42"
        fingerprint = "aB" * 32
        snapshot = f"Phalanx-Issue-Snapshot: {fingerprint}"
        author = "Co-authored-by: Agent <agent@example.com>"
        cases = {
            "standard": (f"{scope}\n{snapshot}", True),
            "blank line between trailers": (f"{scope}\n\n{snapshot}", True),
            "appended coauthor paragraph": (f"{scope}\n{snapshot}\n\n{author}", True),
            "Git sign-off before appended coauthor": (
                f"{scope}\n{snapshot}\nSigned-off-by: Writer <writer@example.com>\n\n{author}", True),
            "separate Refs, delivery, snapshot, and coauthor paragraphs": (
                f"Refs example/repo#42\n\n{scope}\n\n{snapshot}\n\n{author}", True),
            "coauthor in snapshot paragraph": (f"{scope}\n\n{snapshot}\n{author}", True),
            "Refs line precedes trailers in the same paragraph": (f"Refs example/repo#42\n{scope}\n{snapshot}\n{author}", True),
            "body example before standalone Refs": (f"Example:\n{scope}\n{snapshot}\n\nRefs example/repo#42\n\n{author}", False),
            "body example before Refs and trailers": (
                f"Example:\n{scope}\n{snapshot}\n\nRefs example/repo#42\n{scope}\n{snapshot}\n\n{author}", True),
            "body example before Refs and coauthor": (
                f"Example:\n{scope}\n{snapshot}\n\nRefs example/repo#42\n{author}", False),
            "body example before coauthor without Refs": (f"Example:\n{scope}\n{snapshot}\n\n{author}", False),
            "body example before valid split footer without Refs": (
                f"Example:\n{scope}\n{snapshot}\n\n{scope}\n\n{snapshot}\n\n{author}", True),
            "Git whitespace and key casing": (
                f"phalanx-full-delivery:\tEXAMPLE/REPO#42  \r\n{snapshot}\r\n", True),
            "body prose preceding mentions": (f"This is only an example:\nThis is prose.\n{scope}\n{snapshot}", False),
            "body mentions before unrelated footer": (f"{scope}\n{snapshot}\n\nMore explanation.\n\n{author}", False),
            "wrong repository": (f"{scope.replace('example/repo', 'other/repo')}\n{snapshot}", False),
            "wrong issue": (f"{scope.replace('#42', '#43')}\n{snapshot}", False),
            "duplicate scope across paragraphs": (f"{scope}\n\n{scope}\n{snapshot}", False),
            "empty duplicate scope": (f"{scope}\nPhalanx-Full-Delivery:\n{snapshot}", False),
            "duplicate snapshot across paragraphs": (f"{scope}\n{snapshot}\n\n{snapshot}", False),
            "invalid snapshot": (f"{scope}\n{snapshot[:-1]}g", False),
            "missing snapshot": (f"{scope}\n{author}", False),
        }
        for case, (footer, valid) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(delivered_issue_snapshot(f"Deliver change\n\n{footer}", "example/repo", 42),
                                 fingerprint.lower() if valid else None)

    def test_verified_check_in_reconciles_only_full_unreopened_source_issues(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        queue = "/v1/repositories/repo/issue-closures"
        config = {"reconciler_id": "local", "repositories": {"repo": {"base_branch": "main"}}}
        merge_time = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="seconds")
        from phalanx.issue_snapshot import read_issue_snapshot

        issue = {"number": 42, "html_url": "https://github.com/example/repo/issues/42", "updated_at": merge_time,
                 "title": "Ship the initial change", "body": "Original requirements"}
        cases = (
            ("bot merge", "Fixes example/repo#42", True, "open", "closed", ["POST", "PATCH"]),
            ("no keyword", "", True, "open", "closed", ["POST", "PATCH"]),
            ("comment already written", "Fixes #42", True, "open", "closed", ["PATCH"]),
            ("partial", "Part of #42", False, "open", "skipped", []),
            ("edited after merge", "Fixes example/repo#42", False, "open", "skipped", []),
            ("legacy trailer", "Refs #42", True, "open", "skipped", []),
            ("owner comment after snapshot", "Refs #42", True, "open", "skipped", []),
            ("owner comment just before closure", "Refs #42", True, "open", "skipped", ["POST"]),
            ("quoted", "`example\nFixes #42\n`", False, "open", "skipped", []),
            ("already closed", "Fixes #42", True, "closed", "already_closed", []),
            ("reopened", "Fixes #42", True, "open", "skipped", []),
            ("reopened during reconciliation", "Fixes #42", True, "open", "skipped", ["POST"]),
            ("closed during history scan", "Fixes #42", True, "open", "already_closed", ["POST"]),
            ("uncertain comment applied", "Fixes #42", True, "open", "closed", ["POST", "PATCH"]),
            ("uncertain comment absent", "Fixes #42", True, "open", "skipped", ["POST"]),
            ("rate limited", "Fixes #42", True, "open", "closed", ["POST", "POST", "PATCH"]),
            ("merged draft", "Fixes #42", True, "open", None, []),
        )
        for index, (name, body, full, state, outcome, methods) in enumerate(cases):
            with self.subTest(name=name):
                pr_url = f"https://github.com/example/repo/pull/{7 + index}"
                status, item = self.request("/v1/items", OWNER, {
                    "repository_id": "repo", "goal": name, "target_branch": "main",
                    "publication_mode": "draft" if name == "merged draft" else "ready",
                    "source_issue": {"repository": "example/repo", "number": 42}})
                self.assertEqual(status, 201, item)
                path = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
                self.assertEqual(self.request(path + "/issue-closure", RUNNER,
                                              {"claim_id": uuid4().hex})[0], 409)
                writer_token = f"{index:032x}"
                claimed = claim_stage(self, item["id"], writer_token, session_ref=f"closure-{index}")
                version, attempt = claimed["execution"]["version"], claimed["attempt_id"]
                for stage, evidence in (("development", {"candidate": HEAD}),
                                        ("self_review", {"reviewed_candidate": HEAD}),
                                        ("publication", {"pr_url": pr_url})):
                    code, binding = self.request(path + "/result", writer_token, {
                        "expected_version": version, "attempt_id": attempt, "stage": stage,
                        "outcome": "succeeded", **evidence})
                    self.assertEqual(code, 200, binding)
                    version, attempt = binding["version"], binding["writer"]["attempt_id"]
                primary = replace(pull_request(HEAD, item_branch(item["id"]), state="closed"),
                                  number=7 + index, url=pr_url, merged=True, merge_commit_sha=OTHER,
                                  merged_at=merge_time)
                source = {**issue, "state": state}
                mutations = []
                comment = f"Delivered by {pr_url} (verified Phalanx check-in)."
                comment_row = {"id": 1, "user": {"login": "bot", "id": 20}, "body": comment,
                               "html_url": issue["html_url"] + "#issuecomment-1",
                               "created_at": merge_time, "updated_at": merge_time}
                owner_comment = {
                    **comment_row, "id": 2, "user": {"login": "example", "id": 21},
                    "body": "Add another requirement", "html_url": issue["html_url"] + "#issuecomment-2",
                }
                comments = [comment_row] if name == "comment already written" else []
                events = [{"event": "reopened", "created_at": merge_time}] if name == "reopened" else []

                def transport(request, timeout):
                    route = urlsplit(request.full_url).path
                    if route == f"/repos/example/repo/pulls/{primary.number}":
                        payload = {"html_url": pr_url, "number": primary.number, "node_id": "node",
                                   "state": "closed", "merged": True, "draft": False, "mergeable": None,
                                   "head": {"ref": primary.head_ref, "sha": HEAD},
                                   "base": {"ref": "main", "sha": BASE, "repo": {"full_name": "example/repo"}},
                                   "merge_commit_sha": OTHER, "merged_at": merge_time, "body": body}
                        return HTTPResponse(200, {}, json.dumps(payload).encode())
                    if route == f"/repos/example/repo/git/commits/{HEAD}":
                        message = "Deliver change"
                        if full:
                            message += "\n\nRefs example/repo#42\nPhalanx-Full-Delivery: example/repo#42"
                            if name != "legacy trailer":
                                message += f"\n\nPhalanx-Issue-Snapshot: {fingerprint}"
                            message += "\n\nCo-authored-by: reviewer <r@example.com>"
                        return HTTPResponse(200, {}, json.dumps({"sha": HEAD, "message": message}).encode())
                    self.assertIn("/repos/example/repo/issues/42", route)
                    if request.method != "GET":
                        self.assertEqual(api.call(f"/v1/items/{item['id']}")["execution"]["state"]["status"],
                                         "completed")
                        mutations.append(request.method)
                        data = json.loads(request.data)
                        if request.method == "POST":
                            self.assertEqual(data["body"], comment)
                            if name == "rate limited" and mutations == ["POST"]:
                                return HTTPResponse(429, {"Retry-After": "60"}, b"{}")
                            if name == "reopened during reconciliation":
                                events.append({"event": "reopened", "created_at": datetime.now(UTC).isoformat()})
                            if name != "uncertain comment absent":
                                comments.append(comment_row)
                            if name == "owner comment just before closure":
                                comments.append(owner_comment)
                            if name.startswith("uncertain comment"):
                                return HTTPResponse(500, {}, b"{}")
                            return HTTPResponse(201, {}, request.data)
                        self.assertEqual(data, {"state": "closed", "state_reason": "completed"})
                        source["state"] = "closed"
                    elif (name == "closed during history scan" and mutations == ["POST"]
                          and route.endswith("/events")):
                        source["state"] = "closed"
                    result = events if route.endswith("/events") else comments if route.endswith("/comments") else source
                    return HTTPResponse(200, {}, json.dumps(result).encode())

                github = GitHubClient("example", "repo", token="token", transport=transport)
                fingerprint = read_issue_snapshot(github, 42, delivery_comment=comment)["fingerprint"]
                if name == "owner comment after snapshot":
                    comments.append(owner_comment)
                reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                                        github_client=lambda *args, **kwargs: github)
                reads = FakeGitHub([primary], parents=(BASE, HEAD))
                with patch.multiple(github, list_matching_pull_requests=reads.list_matching_pull_requests,
                                    get_commit_parents=reads.get_commit_parents):
                    first = reconciler.run_pass()
                    if name.startswith("uncertain comment") or name == "rate limited":
                        self.assertEqual(mutations, ["POST"])
                        error, = first["errors"]
                        status = 429 if name == "rate limited" else 500
                        self.assertIn(f"comment on source issue: GitHub returned HTTP {status}", error)
                        self.assertGreater(reconciler.backoff["repo"], reconciler.clock())
                        self.assertEqual(api.call(queue)["items"], [])
                        with write_transaction(self.path) as db:
                            db.execute("UPDATE transition_history SET created_at=? "
                                       "WHERE execution_id=? AND event='issue_closure_claimed'",
                                       ((datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                                        item["execution"]["id"]))
                        reconciler.backoff.clear()
                    else:
                        self.assertEqual(first, {"observed": 1, "checked": 0, "errors": []})
                    self.assertEqual(reconciler.run_pass(), {"observed": 0, "checked": 0, "errors": []})
                self.assertEqual(mutations, methods)
                self.assertEqual(api.call(queue)["items"], [])
                closure_events = [entry["details"] for entry in api.call(path + "/timeline")
                                  if entry["event"] == "issue_closure"]
                if name == "merged draft":
                    delivered = api.call(f"/v1/items/{item['id']}")["execution"]["state"]
                    self.assertEqual(delivered["final_output"]["merge_commit"], OTHER)
                    self.assertEqual(delivered["publication_mode"], "draft")
                    self.assertEqual(closure_events, [])
                    continue
                details, = closure_events
                self.assertEqual((details["outcome"], details["pr_url"]), (outcome, pr_url))
                self.assertTrue(details["reason"])
                self.assertEqual(api.call(path + "/issue-closure", {
                    "claim_id": details["claim_id"], "outcome": outcome, "reason": details["reason"],
                }), {"recorded": False})

    def test_pass_uses_execution_pages_for_report_target_branch_and_draft_mode(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Draft on release", "target": "checked_in",
            "target_branch": "release", "publication_mode": "draft"})
        self.assertEqual(status, 201, item)
        self.assertEqual(self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Report", "target": "report",
            "source_issue": {"repository": "example/repo", "number": 42}})[0], 201)
        github = FakeGitHub([replace(pull_request(HEAD, item_branch(item["id"]), draft=True),
                                    base_ref="release")],
                            feedback_error=GitHubError("graphql", "must not read draft feedback"))
        config = {"reconciler_id": "local", "validation_policy": "missing-policy.json",
                  "repositories": {"repo": {"base_branch": "main"}}}
        reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                                github_client=lambda *args, **kwargs: github)
        with patch.object(api, "call", wraps=api.call) as calls:
            self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
        paths = [call.args[0] for call in calls.call_args_list]
        self.assertFalse(any(path.startswith("/v1/items/") and path.count("/") == 3 for path in paths), paths)
        observation, = [call.args[1] for call in calls.call_args_list
                        if call.args[0].endswith("/github-observation")]
        self.assertEqual(observation["target_base"], "release")
        self.assertNotIn("feedback", observation)
        self.assertNotIn("checks", observation)

    def test_real_operator_summary_enriches_merged_ready_prs_and_skips_terminal_primary_prs(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        config = {"reconciler_id": "local", "repositories": {"repo": {"base_branch": "main"}}}
        owner = APIClient(self.url, OWNER)
        for merged_head, merge_base in ((HEAD, "main"), (OTHER, "main"), (HEAD, "other"), (None, "main")):
            with self.subTest(merged_head=merged_head, merge_base=merge_base):
                status, item = self.request("/v1/items", OWNER, {
                    "repository_id": "repo", "goal": "Ship it", "target": "ready_for_check_in",
                    "source_issue": {"repository": "example/repo", "number": 42}})
                self.assertEqual(status, 201, item)
                primary = "https://github.com/example/repo/pull/7"
                revision = {"head": HEAD, "base": BASE}
                ready = {"target": "ready_for_check_in", "stage": "delivery", "status": "completed",
                         "candidate": HEAD, "primary_pr": primary, "ready_revision": revision,
                         "final_output": {"url": primary, "revision": revision}}
                with write_transaction(self.path) as db:
                    db.execute("UPDATE executions SET state_json=? WHERE id=?",
                               (json.dumps(ready),
                                item["execution"]["id"]))
                initialize(self.path)
                rows = api.call("/v1/operator/executions?kind=closed&outcome=ready_for_check_in")["items"]
                execution_id = item["execution"]["id"]
                row = next(row for row in rows if row["id"] == execution_id)
                self.assertEqual(row["output"], {"kind": "pr", "url": primary})
                pull = pull_request(HEAD, "topic/registered-ready")
                if merged_head == HEAD and merge_base == "main":
                    # Historical closure must not hide a later open observation of the same PR.
                    for pr_state in ("closed", "open"):
                        response = api.call(f"/v1/items/{item['id']}/executions/{execution_id}/github-observation", {
                            "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                            "pr": {"number": 7, "state": pr_state, "merged": False, "draft": False,
                                   "head_ref": pull.head_ref, "head_sha": HEAD, "base_ref": "main", "base_sha": BASE},
                        })
                        self.assertTrue(response["recorded"])
                github = FakeGitHub([pull], parents=(BASE, merged_head))
                reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                                        github_client=lambda *args, **kwargs: github)
                self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
                if merged_head is not None:
                    github.pulls = [replace(pull, state="closed", head_sha=merged_head, merged=True, base_ref=merge_base,
                                            merge_commit_sha=BASE, merged_at="2026-11-24T06:33:57Z")]
                else:
                    github.pulls = [replace(pull, state="closed")]
                with patch.object(github, "is_on_branch", return_value=True) as compare:
                    self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
                if merged_head is None or merge_base != "main":
                    rows = api.call("/v1/operator/executions?kind=closed&outcome=ready_for_check_in")["items"]
                    row = next(row for row in rows if row["id"] == execution_id)
                    self.assertEqual((row["pr"]["url"], row["pr"]["state"]),
                                     (primary, "closed" if merged_head is None else "merged"))
                    if merged_head is not None:
                        flag = {"kind": "merge_outside_check_in_target", "item_id": item["id"],
                                "execution_id": execution_id}
                        review_flag(owner.call, item["id"], execution_id, flag["kind"], "Merged by the owner")
                        # A pass that already selected the PR can still post fresh metadata.
                        response = api.call(f"/v1/items/{item['id']}/executions/{execution_id}/github-observation", {
                            "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                            "pr": {"number": 7, "state": "closed", "merged": True, "draft": False,
                                   "head_ref": pull.head_ref, "head_sha": merged_head, "base_ref": merge_base,
                                   "base_sha": BASE, "merge_commit": BASE, "additions": 17},
                        })
                        self.assertTrue(response["recorded"])
                    with patch.object(reconciler, "github_client") as client:
                        for _ in range(2):
                            self.assertEqual(reconciler.run_pass(), {"observed": 0, "checked": 0, "errors": []})
                        client.assert_not_called()
                    if merged_head is not None:
                        self.assertFalse(any(all(entry[key] == value for key, value in flag.items())
                                             for entry in owner.call("/v1/flags")["flags"]))
                    continue
                if merged_head != HEAD:
                    compare.assert_called_once_with(HEAD, merged_head)
                else:
                    compare.assert_not_called()
                done = api.call("/v1/operator/executions?kind=closed&outcome=checked_in")["items"]
                row = next(row for row in done if row["id"] == item["execution"]["id"])
                self.assertEqual(row["delivery"]["merge_commit"], BASE)
                output = api.call(f"/v1/items/{item['id']}")["execution"]["state"]["final_output"]
                self.assertEqual(output["revision"]["head"], merged_head)
                self.assertEqual(api.call("/v1/repositories/repo/issue-closures")["items"], [])

    def test_pending_ready_pr_is_listed_behind_a_full_page_of_settled_ready_prs(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)

        def ready(goal, number):
            code, item = self.request("/v1/items", OWNER, {
                "repository_id": "repo", "goal": goal, "target": "ready_for_check_in"})
            self.assertEqual(code, 201, item)
            primary = f"https://github.com/example/repo/pull/{number}"
            revision = {"head": HEAD, "base": BASE}
            state = {"target": "ready_for_check_in", "stage": "delivery", "status": "completed",
                     "candidate": HEAD, "primary_pr": primary, "ready_revision": revision,
                     "final_output": {"url": primary, "revision": revision}}
            with write_transaction(self.path) as db:
                db.execute("UPDATE executions SET state_json=? WHERE id=?", (json.dumps(state), item["execution"]["id"]))
            return item, state

        # Closed pages are newest first: settled rows created later fill the whole first page.
        pending, _ = ready("Pending ready PR", 7)
        settled = [ready(f"Settled ready PR {number}", number) for number in range(8, 108)]
        initialize(self.path)
        for number, (item, _) in enumerate(settled, start=8):
            response = api.call(f"/v1/items/{item['id']}/executions/{item['execution']['id']}/github-observation", {
                "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
                "pr": {"number": number, "state": "closed", "merged": False, "draft": False,
                       "head_ref": item_branch(item["id"]), "head_sha": HEAD, "base_ref": "main", "base_sha": BASE}})
            self.assertTrue(response["recorded"])
        with write_transaction(self.path) as db:
            source = settled[-1][0]["execution"]["id"]
            db.execute("""WITH RECURSIVE history(n) AS (
                VALUES (1) UNION ALL SELECT n+1 FROM history WHERE n<2001
            )
            INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at,queue_repository)
            SELECT 'historical-' || n,item_id,version,state_json,created_at,updated_at,queue_repository
            FROM executions CROSS JOIN history WHERE id=?""", (source,))
            db.execute("""INSERT INTO operator_pr
                SELECT execution.id,pr.url,pr.number,pr.state,pr.draft,pr.merged,pr.head_sha,
                       pr.additions,pr.deletions,pr.ci,pr.ci_head_sha,pr.duplicate_count
                FROM executions execution CROSS JOIN operator_pr pr
                WHERE execution.id LIKE 'historical-%' AND pr.execution_id=?""", (source,))
        unfiltered = api.call("/v1/operator/executions?kind=closed&limit=100&outcome=ready_for_check_in")
        self.assertNotIn(pending["execution"]["id"], [row["id"] for row in unfiltered["items"]])
        self.assertIsNotNone(unfiltered["next_cursor"])
        page = api.call("/v1/operator/executions?kind=closed&limit=100&pending_ready_pr=true")
        self.assertEqual(([row["id"] for row in page["items"]], page["next_cursor"]),
                         ([pending["execution"]["id"]], None))
        self.assertEqual(self.get("/v1/operator/executions?kind=open&pending_ready_pr=true", RUNNER)[0], 400)

        config = {"reconciler_id": "local", "repositories": {"repo": {"base_branch": "main"}}}
        github = FakeGitHub([pull_request(HEAD, "topic/registered-ready")])
        reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                                github_client=lambda *args, **kwargs: github)
        with patch.object(api, "call", wraps=api.call) as calls:
            self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
        self.assertEqual([call.args[0] for call in calls.call_args_list if "pending_ready_pr" in call.args[0]],
                         ["/v1/operator/executions?kind=closed&limit=100&outcome=ready_for_check_in&pending_ready_pr=true"])

        # A changed primary PR has no closed observation, so it is pending again.
        changed, state = settled[0]
        with write_transaction(self.path) as db:
            db.execute("UPDATE executions SET state_json=? WHERE id=?",
                       (json.dumps(dict(state, primary_pr="https://github.com/example/repo/pull/999")),
                        changed["execution"]["id"]))
        initialize(self.path)
        page = api.call("/v1/operator/executions?kind=closed&limit=100&pending_ready_pr=true")
        self.assertEqual({row["id"] for row in page["items"]},
                         {pending["execution"]["id"], changed["execution"]["id"]})

    def test_stopped_primary_pr_is_flagged_only_if_merged_and_no_longer_polled(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        config = {"reconciler_id": "local", "repositories": {"repo": {"base_branch": "main"}}}
        primary = "https://github.com/example/repo/pull/7"
        pending = "/v1/operator/executions?kind=closed&pending_terminal_pr=true"
        owner = APIClient(self.url, OWNER)
        for stop_route, status, merged, historical in (("cancel", "cancelled", True, False),
                                                       ("cancel", "cancelled", False, False),
                                                       ("close-failure", "failed", True, False),
                                                       ("cancel", "cancelled", True, True)):
            with self.subTest(status=status, merged=merged, historical=historical):
                target = "ready_for_check_in" if status == "cancelled" else "checked_in"
                code, item = self.request("/v1/items", OWNER, {
                    "repository_id": "repo", "goal": f"Stop work ({status}, merged={merged}, historical={historical})",
                    "target": target})
                self.assertEqual(code, 201, item)
                item_path = f"/v1/items/{item['id']}"
                path = f"{item_path}/executions/{item['execution']['id']}"
                waiting = dict(item["execution"]["state"], stage="delivery", status="waiting_for_external",
                               candidate=HEAD, primary_pr=primary,
                               wait={"reason": "Awaiting GitHub", "trigger": "observation"})
                with write_transaction(self.path) as db:
                    db.execute("UPDATE executions SET state_json=? WHERE id=?",
                               (json.dumps(waiting), item["execution"]["id"]))
                initialize(self.path)
                code, stopped = self.request(f"{path}/{stop_route}", OWNER, {
                    "expected_version": item["execution"]["version"], "reason": "Stop work"})
                self.assertEqual(code, 200, stopped)
                before = api.call(item_path)["execution"]
                self.assertEqual(before["state"]["status"], status)
                opened = pull_request(OTHER, "topic/registered-primary")
                closed = replace(opened, state="closed", merged=merged,
                                 merge_commit_sha=BASE if merged else None,
                                 merged_at=datetime.now(UTC).isoformat() if merged else None)
                github = FakeGitHub([opened])
                reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                                        github_client=lambda *args, **kwargs: github)
                with patch.object(github, "get_pull_request", wraps=github.get_pull_request) as read:
                    self.assertEqual(reconciler.run_pass(), {"observed": 0, "checked": 0, "errors": []})
                    github.pulls = [closed]
                    route = f"{path}/github-observation"
                    observation = {
                        "target_base": "main",
                        "pr": {"number": 7, "state": "closed", "merged": merged, "draft": False,
                               "head_ref": closed.head_ref, "head_sha": OTHER, "base_ref": "main",
                               "base_sha": BASE, "merge_commit": closed.merge_commit_sha,
                               "merged_at": closed.merged_at},
                    }
                    if historical:
                        # A persisted observation can predate the execution's close clock.
                        api.call(route, dict(observation, observed_at=(datetime.now(UTC) - timedelta(days=1)).isoformat()))
                    else:
                        self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
                    self.assertNotIn(before["id"], {row["id"] for row in api.call(pending)["items"]})
                    merge_kinds = {"merge_after_execution_stopped", "merge_outside_check_in_target"}
                    flags = {flag["kind"]: flag for flag in owner.call("/v1/flags")["flags"]
                             if flag["execution_id"] == before["id"] and flag["kind"] in merge_kinds}
                    expected = set()
                    if merged and not historical:
                        expected.add("merge_after_execution_stopped")
                    if merged and target == "ready_for_check_in":
                        expected.add("merge_outside_check_in_target")
                    self.assertEqual(flags.keys(), expected)
                    for kind, flag in flags.items():
                        self.assertIn(primary, flag["reason"])
                        review_flag(owner.call, item["id"], before["id"], kind, "Owner merged it on purpose")
                    if merged:
                        # An already in-flight pass may post new metadata for the same merge.
                        observation["pr"]["additions"] = 17
                        api.call(route, dict(observation, observed_at=datetime.now(UTC).isoformat()))
                    self.assertFalse(any(flag["execution_id"] == before["id"] and flag["kind"] in merge_kinds
                                         for flag in owner.call("/v1/flags")["flags"]))
                    self.assertEqual(reconciler.run_pass(), {"observed": 0, "checked": 0, "errors": []})
                    self.assertEqual([call.args for call in read.call_args_list], [(7,)] * (1 if historical else 2))
                after = api.call(item_path)["execution"]
                # Each recorded review is one audit event; the closed state never changes.
                self.assertEqual((after["version"], after["state"]), (before["version"] + len(expected), before["state"]))

    def test_registered_primary_nondefault_head_replaces_historical_observation(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "repo", "goal": "Follow-up", "target": "checked_in", "target_branch": "main"})
        self.assertEqual(status, 201, item)
        route = f"/v1/items/{item['id']}/executions/{item['execution']['id']}"
        old = pull_request(OTHER, item_branch(item["id"]), state="closed")
        api.call(route + "/github-observation", {
            "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
            "pr": {"number": 7, "state": "closed", "merged": True, "draft": False,
                   "head_ref": old.head_ref, "head_sha": OTHER, "base_ref": "main",
                   "base_sha": BASE, "merge_commit": BASE}})
        primary = "https://github.com/example/repo/pull/8"
        assignment = claim_stage(self, item["id"], "w" * 32)
        version, attempt = assignment["execution"]["version"], assignment["attempt_id"]
        for stage, evidence in (("development", {"candidate": HEAD}),
                                ("self_review", {"reviewed_candidate": HEAD}),
                                ("publication", {"pr_url": primary})):
            code, binding = self.request(route + "/result", "w" * 32, {
                "expected_version": version, "attempt_id": attempt, "stage": stage,
                "outcome": "succeeded", **evidence})
            self.assertEqual(code, 200, binding)
            version, attempt = binding["version"], binding["writer"]["attempt_id"]
        current = replace(pull_request(HEAD, "codex/registered-primary", state="closed"),
                          number=8, merged=True, merge_commit_sha=BASE,
                          merged_at="2026-11-24T06:33:57Z")
        github = FakeGitHub([old, current], listed=[old], parents=(OTHER, HEAD))
        config = {"reconciler_id": "local", "repositories": {"repo": {"base_branch": "main"}}}
        reconciler = Reconciler(config, self.root / "state", api, github_token="token",
                               github_client=lambda *args, **kwargs: github)
        with patch.object(github, "get_pull_request", wraps=github.get_pull_request) as reads:
            self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
        reads.assert_called_once_with(8)
        done = api.call(f"/v1/items/{item['id']}")["execution"]["state"]
        self.assertEqual(done["status"], "completed")
        self.assertEqual((done["final_output"]["url"], done["final_output"]["revision"]["head"]),
                         (primary, HEAD))
        with connect(self.path, mode="ro") as db:
            urls = {row[0] for row in db.execute(
                "SELECT pr_url FROM github_observations WHERE execution_id=?", (item["execution"]["id"],))}
        self.assertEqual(urls, {"https://github.com/example/repo/pull/7", primary})


class ClosureDiscoveryTest(unittest.TestCase):
    def test_ten_empty_repositories_use_one_read_instead_of_ten(self):
        remotes = {f"repo{i}": f"https://github.com/example/repo{i}" for i in range(10)}
        for old_server in (False, True):
            with self.subTest(old_server=old_server), TemporaryDirectory() as directory:
                api = FakeAPI([], remotes)
                reconciler = Reconciler({"repositories": dict.fromkeys(remotes, {}),
                                         "reconciler_id": "test"}, Path(directory), api, github_token="test")
                call = api.call

                def discover(path, body=None):
                    if old_server and path.startswith("/v1/issue-closure-discovery?"):
                        api.calls.append(path)
                        raise APIError("Not Found", 404)
                    return call(path, body)

                with patch.object(api, "call", side_effect=discover):
                    errors = []
                    reconciler.discover_source_issues(remotes, errors)
                self.assertEqual(errors, [])
                self.assertEqual(sum(path.startswith("/v1/issue-closure-discovery?") for path in api.calls), 1)
                self.assertEqual(sum(path.endswith("/issue-closures") for path in api.calls), 10 if old_server else 0)

    def test_failed_batch_retains_per_repository_failures_and_progress(self):
        remotes = {repo: f"https://github.com/example/{repo}" for repo in ("bad", "good", "unmapped", "paused")}
        with TemporaryDirectory() as directory:
            api = FakeAPI([], remotes)
            reconciler = Reconciler({"repositories": dict.fromkeys(("bad", "good", "paused"), {}),
                                     "reconciler_id": "test"}, Path(directory), api, github_token="test")
            reconciler.backoff["paused"] = reconciler.clock() + 60
            original = api.call
            candidate = {"item_id": "good-item", "execution_id": "good-execution"}

            def call(path, body=None):
                if path.startswith("/v1/issue-closure-discovery?"):
                    self.assertEqual(parse_qs(urlsplit(path).query), {"repository_id": ["bad", "good"]})
                    raise APIError("batch unavailable", 500)
                if path == "/v1/repositories/bad/issue-closures":
                    raise APIError("bad queue", 500)
                if path == "/v1/repositories/good/issue-closures":
                    return {"items": [candidate], "next_cursor": "good-execution"}
                if path == "/v1/items/good-item/executions/good-execution/issue-closure":
                    return {"claimed": False}  # Another runner already took the discovered work.
                if path == "/v1/repositories/good/issue-closures?after=good-execution":
                    return {"items": [], "next_cursor": None}
                return original(path, body)

            errors = []
            with patch.object(api, "call", side_effect=call) as requests:
                reconciler.discover_source_issues(remotes, errors)
            self.assertEqual(errors, ["Source issue closure discovery: batch unavailable",
                                      "bad: source issue closures: bad queue"])
            self.assertIn("/v1/repositories/good/issue-closures?after=good-execution",
                          [request.args[0] for request in requests.call_args_list])


class ReconcilerPassTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = 1000.0
        self.github = {}
        self.config = {"reconciler_id": "local", "repositories": {}}

    def reconciler(self, api, **options):
        return Reconciler(self.config, self.root / "state", api, github_token="token",
                          clock=lambda: self.now,
                          github_client=lambda owner, name, token: self.github[name.lower()],
                          **options)

    def reconciler_config_file(self, repositories):
        path = self.root / "reconciler.json"
        path.write_text(json.dumps({
            "base_url": "http://localhost",
            "reconciler_id": "local",
            "repositories": repositories,
        }), encoding="utf-8")
        return path

    def repository(self, branches):
        """A checkout whose origin names github.com but fetches from a local bare repository."""
        bare, source, checkout = self.root / "remote.git", self.root / "source", self.root / "checkout"
        git(self.root, "init", "--bare", "-b", "main", str(bare))
        git(self.root, "init", "-b", "main", str(source))
        (source / "app.py").write_text("print('hello')\n")
        git(source, "add", ".")
        git(source, "commit", "-m", "start")
        git(source, "push", str(bare), "main")
        heads = {}
        for branch, ahead in branches.items():
            git(source, "checkout", "-b", branch, "main")
            if ahead:
                (source / "feature.py").write_text("x = 1\n")
                git(source, "add", ".")
                git(source, "commit", "-m", "feature")
            git(source, "push", str(bare), branch)
            heads[branch] = git(source, "rev-parse", "HEAD")
        git(self.root, "clone", bare.as_uri(), str(checkout))
        git(checkout, "remote", "set-url", "origin", "https://github.com/example/repo.git")
        global_git_config(self, (f"url.{bare.as_uri()}.insteadOf", "https://github.com/example/repo.git"))
        self.config["repositories"]["repo"] = {"checkout": str(checkout), "base_branch": "main"}
        return checkout, heads

    def test_new_repository_mapping_is_loaded_on_the_next_pass(self):
        initial = {"repo": {"checkout": str(self.root / "repo"), "base_branch": "main"}}
        config_path = self.reconciler_config_file(initial)
        api = FakeAPI([execution("one", "repo"), execution("two", "new")], {
            "repo": "https://github.com/example/repo",
            "new": "https://github.com/example/new",
        })
        reconciler = Reconciler(
            {"base_url": "http://localhost", "reconciler_id": "local", "repositories": initial},
            self.root / "state", api, github_token="token", clock=lambda: self.now,
            config_path=config_path,
        )
        updated = {**initial, "new": {"checkout": str(self.root / "new"), "base_branch": "main"}}
        config_path.write_text(json.dumps({
            "base_url": "http://localhost",
            "reconciler_id": "local",
            "repositories": updated,
        }), encoding="utf-8")
        with patch.object(reconciler, "observe", return_value=(1, None)) as observe, \
                patch.object(reconciler, "reconcile_source_issues"), \
                patch.object(reconciler, "notify_owner"):
            result = reconciler.run_pass()

        self.assertEqual(result, {"observed": 2, "checked": 0, "errors": []})
        self.assertEqual([call.args[0]["repository_id"] for call in observe.call_args_list], ["repo", "new"])
        self.assertIn("new", reconciler.config["repositories"])
        self.assertEqual(api.heartbeats[-1]["deployment_checks"], {"repo": None, "new": None})

    def test_missing_mapping_diagnostic_is_deduplicated_and_clears_after_recovery(self):
        initial = {"repo": {"checkout": str(self.root / "repo"), "base_branch": "main"}}
        config_path = self.reconciler_config_file(initial)
        api = FakeAPI([execution("mapped", "repo"), execution("unmapped", "new")], {
            "repo": "https://github.com/example/repo",
            "new": "https://github.com/example/new",
        })
        reconciler = Reconciler(
            {"base_url": "http://localhost", "reconciler_id": "local", "repositories": initial},
            self.root / "state", api, github_token="token", clock=lambda: self.now,
            config_path=config_path,
        )
        with patch.object(reconciler, "observe", return_value=(1, None)) as observe, \
                patch.object(reconciler, "reconcile_source_issues"), \
                patch.object(reconciler, "notify_owner"):
            first = reconciler.run_pass()
            second = reconciler.run_pass()
            self.assertEqual(first["observed"], 1)
            self.assertEqual(len(first["errors"]), 1)
            self.assertIn("new (1 active)", first["errors"][0])
            self.assertIn("reconciler.json", first["errors"][0])
            self.assertEqual(second["errors"], [])
            self.assertEqual(observe.call_count, 2)

            repaired = {**initial, "new": {"checkout": str(self.root / "new"), "base_branch": "main"}}
            config_path.write_text(json.dumps({
                "base_url": "http://localhost",
                "reconciler_id": "local",
                "repositories": repaired,
            }), encoding="utf-8")
            recovered = reconciler.run_pass()

        self.assertEqual((recovered["observed"], recovered["errors"]), (2, []))
        self.assertEqual(observe.call_count, 4)

    def test_partial_config_write_keeps_last_good_mappings_and_recovers(self):
        initial = {
            repo: {"checkout": str(self.root / repo), "base_branch": "main"}
            for repo in ("repo", "other")
        }
        config_path = self.reconciler_config_file(initial)
        api = FakeAPI([execution("one", "repo"), execution("two", "other"), execution("three", "new")], {
            "repo": "https://github.com/example/repo",
            "other": "https://github.com/example/other",
            "new": "https://github.com/example/new",
        })
        reconciler = Reconciler(
            {"base_url": "http://localhost", "reconciler_id": "local", "repositories": initial},
            self.root / "state", api, github_token="token", clock=lambda: self.now,
            config_path=config_path,
        )
        config_path.write_text('{"base_url":', encoding="utf-8")
        with patch.object(reconciler, "observe", return_value=(1, None)) as observe, \
                patch.object(reconciler, "reconcile_source_issues"), \
                patch.object(reconciler, "notify_owner"):
            first = reconciler.run_pass()
            self.assertEqual(first["observed"], 2)
            self.assertEqual(len(first["errors"]), 2)
            self.assertTrue(any("Cannot load reconciler config" in error for error in first["errors"]))
            self.assertTrue(any("without reconciler mappings" in error for error in first["errors"]))
            self.assertEqual(set(reconciler.config["repositories"]), {"repo", "other"})
            self.assertEqual(reconciler.run_pass()["errors"], [])
            self.assertEqual(observe.call_count, 4)

            repaired = {
                **initial,
                "new": {"checkout": str(self.root / "new"), "base_branch": "main"},
            }
            config_path.write_text(json.dumps({
                "base_url": "http://localhost",
                "reconciler_id": "local",
                "repositories": repaired,
            }), encoding="utf-8")
            recovered = reconciler.run_pass()

        self.assertEqual((recovered["observed"], recovered["errors"]), (3, []))
        self.assertEqual(observe.call_count, 7)

    def test_priority_errors_abort_before_observation(self):
        reconciler = self.reconciler(FakeAPI([], {}))
        with patch("phalanx.reconciler.foreground_priority", side_effect=OSError("denied")), \
                patch.object(reconciler, "_run") as run, self.assertRaisesRegex(OSError, "denied"):
            reconciler.run(Event(), once=True)
        run.assert_not_called()

    def test_incomplete_closed_scan_preserves_open_checks_and_flag_notifications(self):
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "deploy"}}
        item = execution("open")
        api = FakeAPI([item], {"repo": "https://github.com/example/repo"})
        closed_pages = iter(range(100))
        original_call = api.call

        def call(path, body=None):
            if "pending_ready_pr=true" in path:
                return {"items": [], "next_cursor": str(next(closed_pages))}
            return original_call(path, body)

        api.call = call
        reconciler = self.reconciler(api)
        job = ("/v1/items/open/local-checks", HEAD, self.root, ())
        with (patch.object(reconciler, "observe", return_value=(1, job)),
              patch.object(reconciler, "run_checks", return_value=[]) as checks,
              patch.object(reconciler, "notify_owner") as notify):
            result = reconciler.run_pass()

        self.assertEqual((result["observed"], result["checked"]), (1, 1))
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("Closed ready-for-check-in work", result["errors"][0])
        self.assertIn("100-page reconciliation bound", result["errors"][0])
        self.assertIn("/v1/operator/executions?kind=closed&limit=100", api.calls)
        self.assertEqual(api.local_checks, [{"head": HEAD, "failures": []}])
        checks.assert_called_once()
        notify.assert_called_once()

    def test_ref_failure_preserves_last_observation_and_other_item_progress(self):
        checkout, _ = self.repository({})
        self.config["repositories"]["other"] = {"base_branch": "main"}
        self.github["repo"] = FakeGitHub()
        self.github["other"] = FakeGitHub([pull_request(HEAD, item_branch("healthy"))])
        ref = checkout / ".git" / "refs" / "remotes" / "origin" / item_branch("failed")
        ref.parent.mkdir(parents=True, exist_ok=True)
        main = git(checkout, "rev-parse", "origin/main")
        for value in (None, main, "not-a-ref", "f" * 40):
            with self.subTest(ref=value):
                ref.unlink(missing_ok=True)
                if value is not None:
                    ref.write_text(value + "\n")
                api = FakeAPI([execution("failed"), execution("healthy", "other")], {
                    "repo": "https://github.com/example/repo", "other": "https://github.com/example/other"})
                previous = ("failed", {"observed_at": "2026-01-01T00:00:00+00:00", "merged_branch": True})
                api.posts.append(previous)
                reconciler = self.reconciler(api)
                with patch.object(reconciler, "checkout", return_value=checkout):
                    result = reconciler.run_pass()
                failed = value not in (None, main)
                self.assertEqual(result["observed"], 1 if failed else 2)
                self.assertEqual(len(result["errors"]), int(failed))
                self.assertEqual(api.posts[0], previous)
                self.assertEqual(api.posts[-1][0], "healthy")
                if failed:
                    self.assertIn("failed: Git", result["errors"][0])
                    self.assertEqual([item for item, _ in api.posts], ["failed", "healthy"])
                else:
                    observed = api.posts[1][1]
                    if value is None:
                        self.assertNotIn("merged_branch", observed)
                    else:
                        self.assertTrue(observed["merged_branch"])

    def test_hung_fetch_reports_error_without_posting_and_observes_next_item(self):
        self.repository({})
        self.config["repositories"]["other"] = {"base_branch": "main"}
        self.github["repo"] = FakeGitHub()
        self.github["other"] = FakeGitHub([pull_request(HEAD, item_branch("healthy"))])
        api = FakeAPI([execution("hung"), execution("healthy", "other")], {
            "repo": "https://github.com/example/repo", "other": "https://github.com/example/other"})
        with patch("phalanx.reconciler.git", side_effect=ReconcilerError("Git fetch timed out")):
            result = self.reconciler(api).run_pass()
        self.assertEqual((result["observed"], len(result["errors"])), (1, 1))
        self.assertIn("hung: Git fetch timed out", result["errors"][0])
        self.assertEqual([item for item, _ in api.posts], ["healthy"])

    def test_check_cleanup_failure_does_not_abort_later_jobs(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        api = FakeAPI([execution("one"), execution("two")], {"repo": "https://github.com/example/repo"})
        reconciler = self.reconciler(api)
        paths = ["/one/local-checks", "/two/local-checks"]
        jobs = [(path, HEAD, self.root, ()) for path in paths]
        with patch.object(reconciler, "observe", side_effect=[(0, job) for job in jobs]), \
                patch.object(reconciler, "run_checks",
                             side_effect=[subprocess.TimeoutExpired("taskkill", 5), []]):
            result = reconciler.run_pass()
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn(paths[0], result["errors"][0])
        self.assertEqual(api.local_checks, [{"head": HEAD, "failures": []}])

    def test_a_rate_limited_repository_waits_while_others_are_observed(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}, "other": {"base_branch": "main"}}
        first = replace(pull_request(HEAD, item_branch("one")), additions=17, deletions=3)
        self.github["repo"] = FakeGitHub([first, replace(first, number=8)])
        self.github["other"] = FakeGitHub(error=GitHubError("get pull request", "rate limited", 403,
                                                            retry_after_seconds=30))
        api = FakeAPI([execution("one", primary="https://github.com/example/repo/pull/7"),
                       execution("two", "other", "https://github.com/example/other/pull/3")],
                      {"repo": "https://github.com/example/repo", "other": "https://github.com/example/other"})
        reconciler = self.reconciler(api)
        result = reconciler.run_pass()
        self.assertEqual((result["observed"], len(result["errors"])), (1, 1))
        (item, body), = api.posts
        self.assertEqual(item, "one")
        self.assertEqual(body["pr"]["head_sha"], HEAD)
        self.assertEqual((body["pr"]["additions"], body["pr"]["deletions"], body["duplicate_count"]),
                         (17, 3, 1))
        self.assertEqual(body["feedback"], ["alice on app.py: rename this"])
        self.assertNotIn("checks", body)

        api.calls.clear()
        self.assertEqual(reconciler.run_pass()["errors"], [])
        self.assertNotIn("/v1/items/two", api.calls)
        self.now += 61
        self.assertEqual(len(reconciler.run_pass()["errors"]), 1)

    def test_draft_only_delivery_needs_no_check_policy_or_review_read(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        self.config["validation_policy"] = "missing-policy.json"
        self.github["repo"] = FakeGitHub([pull_request(HEAD, item_branch("one"), draft=True)],
                                         feedback_error=GitHubError("graphql", "unavailable"))
        api = FakeAPI([dict(execution("one", primary="https://github.com/example/repo/pull/7"),
                            publication_mode="draft")],
                      {"repo": "https://github.com/example/repo"})
        result = self.reconciler(api).run_pass()
        self.assertEqual(result, {"observed": 1, "checked": 0, "errors": []})
        self.assertTrue(api.posts[0][1]["pr"]["draft"])
        self.assertNotIn("checks", api.posts[0][1])
        self.assertNotIn("feedback", api.posts[0][1])

    def test_an_incomplete_github_read_posts_nothing_and_backs_off(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        self.config["validation_policy"] = "policy.json"
        primary = "https://github.com/example/repo/pull/7"
        api = FakeAPI([execution("one", primary=primary), execution("two", primary=primary)],
                      {"repo": "https://github.com/example/repo"})
        policy = SimpleNamespace(draft_checks=("ci",), local_checks=())
        retry = CheckCollection(GateResult(GateState.BLOCKED, ("rate limited",)), retry_after_seconds=30)
        for collected, github in (
            (retry, FakeGitHub([pull_request(HEAD, "branch", draft=True)])),
            (CheckCollection(GateResult(GateState.SATISFIED, ())), FakeGitHub(
                [pull_request(HEAD, "branch", draft=True)], feedback_error=GitHubError("graphql", "errors"))),
        ):
            self.github["repo"] = github
            reconciler = self.reconciler(api)
            with self.subTest(collected=collected), patch.object(Reconciler, "policy", return_value=policy), \
                    patch("phalanx.reconciler.collect_github_checks", return_value=collected):
                api.calls.clear()
                self.assertEqual(len(reconciler.run_pass()["errors"]), 1)
                self.assertEqual(api.posts, [])
                self.assertNotIn("/v1/items/two", api.calls)
                self.assertGreater(reconciler.backoff["repo"], self.now)

    def test_a_merge_into_the_target_is_posted_with_how_and_when_it_merged(self):
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "deploy"}}
        merged = replace(pull_request(HEAD, item_branch("one"), state="closed"), merged=True,
                         merge_commit_sha=OTHER, merged_at="2026-11-24T06:33:57Z")
        api = FakeAPI([execution("one", primary="https://github.com/example/repo/pull/7")],
                      {"repo": "https://github.com/example/repo"})
        reconciler = self.reconciler(api)
        for parents, on_branch, method in (((BASE, HEAD), False, "merge"), ((BASE,), True, "squash_or_rebase"),
                                           ((BASE,), False, None), ((HEAD, BASE), True, None),
                                           ((), True, None)):
            with self.subTest(method=method):
                self.github["repo"] = FakeGitHub([merged], parents=parents, on_branch=on_branch)
                api.posts.clear()
                self.assertEqual(reconciler.run_pass()["errors"], [])
                (_, body), = api.posts
                self.assertEqual((body["pr"]["merge_method"], body["pr"]["merged_at"]),
                                 (method, "2026-11-24T06:33:57Z"))
                self.assertNotIn("deployment", body)
        # A merge into another base never delivers, so how it merged doesn't matter.
        self.github["repo"] = FakeGitHub([replace(merged, base_ref="dev")], parents=(BASE, HEAD))
        api.posts.clear()
        reconciler.run_pass()
        self.assertNotIn("merge_method", api.posts[0][1]["pr"])

    def test_deployment_is_opt_in_and_keeps_observing_checked_in_items(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        primary = "https://github.com/example/repo/pull/7"
        merged = replace(pull_request(HEAD, item_branch("done"), state="closed"), merged=True,
                         merge_commit_sha=OTHER)
        done = dict(execution("done", primary=primary), outcome="checked_in")
        # A ready-only completion and an unmapped repository must not be deployment work.
        closed = [done, dict(execution("ready"), outcome="ready_for_check_in"),
                  dict(execution("elsewhere", repo="unmapped"), outcome="checked_in")]
        api = FakeAPI([], {"repo": "https://github.com/example/repo"}, closed=closed)
        self.github["repo"] = FakeGitHub([merged], parents=(BASE, HEAD))
        reconciler = self.reconciler(api)
        self.assertEqual(reconciler.run_pass()["observed"], 0)
        self.assertTrue(any("pending_ready_pr=true" in path for path in api.calls))
        self.config["repositories"]["repo"]["post_merge_check"] = "deploy"
        with patch.object(self.github["repo"], "get_commit_checks", create=True,
                          return_value=CommitChecks(OTHER, (), ())) as read:
            result = reconciler.run_pass()
        self.assertEqual((result["observed"], result["checked"], result["errors"]), (1, 0, []))
        read.assert_called_once_with(OTHER, include_statuses=False)
        self.assertEqual(api.posts[0][1]["deployment"],
                         {"commit": OTHER, "check_name": "deploy", "state": "pending"})
        # An incomplete provider read cannot turn the previous deployment into pending or success.
        with patch.object(self.github["repo"], "get_commit_checks", create=True,
                          side_effect=GitHubError("check runs", "rate limited", 429, retry_after_seconds=30)):
            self.assertEqual(len(reconciler.run_pass()["errors"]), 1)
        self.assertEqual(len(api.posts), 1)
        self.assertGreater(reconciler.backoff["repo"], self.now)

    def test_deployment_reads_the_latest_named_check_on_the_merge_commit(self):
        # The failed commit is still the branch tip, so nothing can have recovered it.
        github = SimpleNamespace(get_recent_first_parents=lambda branch: (OTHER,))
        reconciler = self.reconciler(FakeAPI([], {}))
        run = {"id": 2, "name": "deploy", "head_sha": OTHER, "status": "completed", "conclusion": "success"}
        cases = [
            ([], "pending"), ([dict(run, name="CI")], "pending"),
            ([dict(run, status="in_progress", conclusion=None)], "pending"),
            ([run], "deployed"),
            *[([dict(run, conclusion=conclusion)], "failed")
              for conclusion in ("failure", "cancelled", "timed_out", "skipped", "neutral")],
            ([run, dict(run, id=3, status="queued", conclusion=None)], "pending"),
            ([dict(run, id=3), dict(run, conclusion="failure")], "deployed"),
        ]
        for runs, expected in cases:
            with self.subTest(runs=runs):
                github.get_commit_checks = lambda sha, **kw: CommitChecks(sha, tuple(runs), ())
                self.assertEqual(reconciler.deployment(github, "repo", OTHER, "deploy", "main")[0]["state"], expected)
        for invalid in (dict(run, head_sha=HEAD), dict(run, conclusion=None), dict(run, id=None)):
            github.get_commit_checks = lambda sha, **kw: CommitChecks(sha, (invalid,), ())
            with self.assertRaises(GitHubError):
                reconciler.deployment(github, "repo", OTHER, "deploy", "main")

    def test_failed_post_merge_check_recovers_when_any_later_commit_passes(self):
        newest, middle, older = "1" * 40, "2" * 40, "3" * 40
        history = (newest, middle, OTHER, older)

        def deployment(conclusions, *, commit=OTHER, contained=True, error=None, previous=None):
            def checks(sha, **kw):
                conclusion = conclusions.get(sha)
                return CommitChecks(sha, ({
                    "id": 2, "name": "Tests", "head_sha": sha, "conclusion": conclusion,
                    "status": "completed" if conclusion else "in_progress"},), ())
            github = SimpleNamespace(
                get_commit_checks=Mock(side_effect=checks),
                get_recent_first_parents=Mock(return_value=history, side_effect=error),
                is_on_branch=lambda sha, later: contained)
            result, recovery_error = self.reconciler(FakeAPI([], {})).deployment(
                github, "repo", commit, "Tests", "main", previous)
            self.assertEqual((result["commit"], result["check_name"]), (commit, "Tests"))
            self.assertIs(recovery_error, error)
            return result["state"], result.get("recovered_by")

        failed = {OTHER: "failure"}
        self.assertEqual(deployment({**failed, newest: "success"}), ("deployed", newest))
        # The branch tip is still running, or failed again for its own reasons.
        self.assertEqual(deployment({**failed, middle: "success"}), ("deployed", middle))
        self.assertEqual(deployment({**failed, newest: "failure", middle: "success"}), ("deployed", middle))
        # An earlier pass, or a commit without the failed merge, is not recovery.
        self.assertEqual(deployment({**failed, older: "success"}), ("failed", None))
        self.assertEqual(deployment({**failed, newest: "success"}, contained=False), ("failed", None))
        self.assertEqual(deployment({**failed, newest: "success"}, error=GitHubError("tip", "rate limited", 429)),
                         ("failed", None))
        # A later failure keeps its own flag after the earlier one recovered.
        self.assertEqual(deployment({**failed, middle: "success", newest: "failure"}, commit=newest), ("failed", None))
        # A pending rerun doesn't end a recorded failure; its own pass does.
        previous = {"commit": OTHER, "check_name": "Tests", "state": "failed"}
        self.assertEqual(deployment({}), ("pending", None))
        self.assertEqual(deployment({}, previous=previous), ("failed", None))
        self.assertEqual(deployment({}, previous=dict(previous, check_name="Other")), ("pending", None))
        self.assertEqual(deployment({OTHER: "success"}, previous=previous), ("deployed", None))

    def test_failed_merges_share_later_check_reads_within_a_pass(self):
        first, second, tip = "1" * 40, "2" * 40, "3" * 40
        github = SimpleNamespace(
            get_commit_checks=Mock(side_effect=lambda sha, **kw: CommitChecks(sha, ({
                "id": 2, "name": "Tests", "head_sha": sha, "status": "completed", "conclusion": "failure"},), ())),
            get_recent_first_parents=Mock(return_value=(tip, second, first)))
        reconciler = self.reconciler(FakeAPI([], {}))
        for commit in (first, second):
            self.assertEqual(reconciler.deployment(github, "repo", commit, "Tests", "main")[0]["state"], "failed")
        github.get_recent_first_parents.assert_called_once_with("main")
        self.assertEqual([call.args[0] for call in github.get_commit_checks.call_args_list].count(tip), 1)

    def failed_deployments(self, count):
        """Recorded failures on a red main, as an API that stores posted deployments and a counting GitHub."""
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "Tests"}}
        closed, pulls = [], []
        for number in range(1, count + 1):
            primary = f"https://github.com/example/repo/pull/{number}"
            merge = f"{number:040x}"
            closed.append(dict(execution(f"item{number}", primary=primary), outcome="checked_in",
                               deployment={"commit": merge, "check_name": "Tests", "state": "failed"}))
            pulls.append(replace(pull_request(HEAD, item_branch(f"item{number}"), state="closed"), number=number,
                                 url=primary, merged=True, merge_commit_sha=merge))
        api = FakeAPI([], {"repo": "https://github.com/example/repo"}, closed=closed)
        original_call = api.call

        def call(path, body=None):
            result = original_call(path, body)
            if path.endswith("/github-observation"):
                row, = (row for row in closed if row["item_id"] == path.split("/")[3])
                row["deployment"] = body["deployment"]
            return result

        api.call = call
        later = [f"{number:040x}" for number in range(1000, 1030)]
        passing = set()
        github = self.github["repo"] = FakeGitHub(pulls)
        github.get_commit_checks = Mock(side_effect=lambda sha, **kw: CommitChecks(sha, ({
            "id": 2, "name": "Tests", "head_sha": sha, "status": "completed",
            "conclusion": "success" if sha in passing else "failure"},), ()))
        github.get_recent_first_parents = Mock(return_value=tuple(later))
        github.is_on_branch = Mock(return_value=True)
        return api, github, passing, later

    def test_many_recorded_failures_take_turns_within_a_fixed_request_cost(self):
        api, github, passing, later = self.failed_deployments(23)
        # A merge without a recorded failure never waits for a turn.
        api.closed[0]["deployment"] = None
        reconciler = self.reconciler(api)
        self.assertEqual(reconciler.run_pass(), {"observed": RECOVERY_CHECKS + 1, "checked": 0, "errors": []})
        self.assertIn("item1", [item for item, _ in api.posts])
        api.posts.clear()
        passes = -(-23 // RECOVERY_CHECKS)
        for _ in range(passes):
            github.get_commit_checks.reset_mock()
            github.get_recent_first_parents.reset_mock()
            self.assertEqual(reconciler.run_pass()["observed"], RECOVERY_CHECKS)
            self.assertEqual(github.get_commit_checks.call_count, RECOVERY_CHECKS + RECOVERY_COMMITS)
            github.get_recent_first_parents.assert_called_once_with("main")
        self.assertEqual({item for item, _ in api.posts}, {row["item_id"] for row in api.closed})
        # Once main passes, every failure clears within one round of turns.
        passing.add(later[0])
        for _ in range(passes):
            self.assertEqual(reconciler.run_pass()["errors"], [])
        self.assertEqual({(row["deployment"]["state"], row["deployment"]["recovered_by"]) for row in api.closed},
                         {("deployed", later[0])})
        self.assertEqual(reconciler.run_pass()["observed"], 0)

    def test_a_rate_limit_during_the_recovery_search_backs_off_and_is_logged(self):
        api, github, passing, later = self.failed_deployments(8)
        passing.add(later[0])
        limited = GitHubError("list target branch commits", "GitHub returned HTTP 429", 429, retry_after_seconds=300)
        github.get_recent_first_parents.side_effect = limited
        reconciler = self.reconciler(api)
        result = reconciler.run_pass()
        # The known failure is still reported, and nothing else is read for the repository.
        (item, body), = api.posts
        self.assertEqual(body["deployment"]["state"], "failed")
        self.assertEqual(result["errors"], [f"{item}: {limited}"])
        self.assertEqual(reconciler.backoff["repo"], self.now + 300)
        self.assertEqual(github.get_commit_checks.call_count, 1)
        self.assertEqual(reconciler.run_pass(), {"observed": 0, "checked": 0, "errors": []})
        # After the backoff, the failures that lost their turn go before the one already read.
        github.get_recent_first_parents.side_effect = None
        self.now += 301
        api.posts.clear()
        self.assertEqual(reconciler.run_pass()["errors"], [])
        self.assertEqual(len(api.posts), RECOVERY_CHECKS)
        self.assertNotIn(item, [posted for posted, _ in api.posts])
        reconciler.run_pass()
        self.assertEqual({row["deployment"]["state"] for row in api.closed}, {"deployed"})

    def test_invalid_deployment_configuration_is_explicit(self):
        for value in ("", " ", 7, "x" * 256):
            self.config["repositories"] = {"repo": {"post_merge_check": value}}
            with self.subTest(value=value), self.assertRaisesRegex(ReconcilerError, "post_merge_check"):
                self.reconciler(FakeAPI([], {}))

    def test_a_merge_into_a_non_deploying_branch_has_no_deployment_signal(self):
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "deploy"}}
        api = FakeAPI([], {"repo": "https://github.com/example/repo"}, closed=[
            dict(execution("done"), outcome="checked_in", target_branch="release")])
        result = self.reconciler(api).run_pass()
        self.assertEqual((result["observed"], result["errors"], api.posts), (0, [], []))

    def test_deployed_and_expired_executions_stop_before_github_or_older_pages(self):
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "deploy"}}
        deployed = dict(execution("deployed"), outcome="checked_in",
                        deployment={"state": "deployed", "check_name": "deploy"})
        expired = dict(execution("expired"), outcome="checked_in",
                       closed_at=(datetime.now(UTC) - DEPLOYMENT_WINDOW).isoformat())
        api = FakeAPI([], {"repo": "https://github.com/example/repo"}, closed=[deployed, expired])
        original_call = api.call

        def call(path, body=None):
            page = original_call(path, body)
            if path == "/v1/operator/executions?kind=closed&limit=100" or "cursor=older" in path:
                # Reading this cursor would walk history beyond the bounded window.
                self.assertNotIn("cursor=", path)
                page["next_cursor"] = "older"
            return page

        api.call = call
        self.assertEqual(self.reconciler(api).run_pass(), {"observed": 0, "checked": 0, "errors": []})
        self.assertNotIn("/v1/items/deployed", api.calls)
        self.assertNotIn("/v1/items/expired", api.calls)
        self.config["repositories"]["repo"].pop("post_merge_check")
        self.reconciler(api).run_pass()
        self.assertEqual(api.heartbeats[-1]["deployment_checks"], {"repo": None})

    def test_completed_ready_prs_are_observed_without_deployment_or_local_checks(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        primary = "https://github.com/example/repo/pull/7"
        ready = dict(execution("ready", primary=primary), stage="delivery", outcome="ready_for_check_in",
                     output={"kind": "pr", "url": primary}, output_revision={"head": HEAD, "base": BASE},
                     closed_at=(datetime.now(UTC) - timedelta(days=30)).isoformat())
        api = FakeAPI([], {"repo": "https://github.com/example/repo"}, closed=[ready])
        merged = replace(pull_request(OTHER, item_branch("ready"), state="closed"), merged=True,
                         merge_commit_sha=BASE, merged_at="2026-11-24T06:33:57Z")
        github = FakeGitHub([merged], parents=(BASE, OTHER))
        self.github["repo"] = github
        reconciler = self.reconciler(api)
        for descendant in (True, False):
            with self.subTest(descendant=descendant), patch.object(
                    github, "is_on_branch", return_value=descendant) as compare:
                api.posts.clear()
                self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})
                compare.assert_called_once_with(HEAD, OTHER)
                observed = api.posts[0][1]["pr"]
                self.assertEqual(observed.get("merged_head_ancestor"), HEAD if descendant else None)
        api.posts.clear()
        with patch.object(github, "is_on_branch",
                          side_effect=GitHubError("compare", "unavailable", 503, retry_after_seconds=1)):
            self.assertEqual(len(reconciler.run_pass()["errors"]), 1)
            self.assertEqual(api.posts, [])
        self.now += 120
        github.pulls = [replace(merged, head_sha=HEAD)]
        with patch.object(github, "is_on_branch", side_effect=AssertionError("No comparison needed")):
            self.assertEqual(reconciler.run_pass()["errors"], [])
        github.pulls = [pull_request(HEAD, item_branch("ready"))]
        with patch.object(reconciler, "policy", side_effect=AssertionError("No local checks after completion")):
            self.assertEqual(reconciler.run_pass(), {"observed": 1, "checked": 0, "errors": []})

    def test_unexpected_execution_errors_are_reported_without_aborting_the_pass(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        self.github["repo"] = FakeGitHub([pull_request(HEAD, item_branch("good"))])
        for error in (KeyError("revision"), TypeError("invalid revision"), RuntimeError("unexpected")):
            with self.subTest(error=error):
                api = FakeAPI([execution("bad"), execution("good")],
                              {"repo": "https://github.com/example/repo"})
                reconciler = self.reconciler(api)
                observe = reconciler.observe

                def observe_one(row, *args):
                    if row["item_id"] == "bad":
                        raise error
                    return observe(row, *args)

                with patch.object(reconciler, "observe", side_effect=observe_one):
                    result = reconciler.run_pass()
                self.assertEqual((result["observed"], result["checked"]), (1, 0))
                self.assertEqual(len(result["errors"]), 1)
                self.assertIn(f"bad: {type(error).__name__}:", result["errors"][0])
                self.assertIn(str(error), result["errors"][0])
                self.assertEqual([item for item, _ in api.posts], ["good"])

    def test_completed_ready_discovery_keeps_its_filter_across_pages(self):
        primary = "https://github.com/example/repo/pull/7"
        ready = dict(execution("ready", primary=primary), stage="delivery", outcome="ready_for_check_in")
        api = FakeAPI([], {})
        original_call = api.call

        def call(path, body=None):
            if "pending_ready_pr=true" in path:
                api.calls.append(path)
                if "cursor=next" in path:
                    return {"items": [ready], "next_cursor": None}
                return {"items": [dict(ready, primary_pr_url=None)], "next_cursor": "next"}
            return original_call(path, body)

        api.call = call
        errors = []
        self.assertEqual(list(self.reconciler(api).executions(errors)), [ready])
        self.assertEqual(errors, [])
        self.assertTrue(any("outcome=ready_for_check_in&pending_ready_pr=true&cursor=next" in path
                            for path in api.calls))

    def test_deployment_pagination_errors_do_not_replay_legacy_history(self):
        self.config["repositories"] = {"repo": {"base_branch": "main", "post_merge_check": "deploy"}}
        candidate = dict(execution("candidate"), outcome="checked_in")

        for error, detail in ((APIError("Page unavailable", status=404), "Page unavailable"),
                              (APIError("Service unavailable", status=503), "Service unavailable"),
                              (None, "pagination cursor repeated")):
            with self.subTest(detail=detail):
                api = FakeAPI([], {}, closed=[candidate])
                original_call = api.call

                def call(path, body=None):
                    if not path.startswith("/v1/operator/deployment-candidates?"):
                        return original_call(path, body)
                    api.calls.append(path)
                    if "cursor=next" not in path:
                        return {"items": [candidate], "next_cursor": "next"}
                    if error is not None:
                        raise error
                    return {"items": [], "next_cursor": "next"}

                errors = []
                with patch.object(api, "call", side_effect=call):
                    self.assertEqual(list(self.reconciler(api).executions(errors)), [candidate])
                self.assertEqual(errors, [f"Recent deployments (repo): {detail}"])
                self.assertFalse(any("kind=closed" in path and "pending_" not in path
                                     for path in api.calls if path.startswith("/v1/operator/executions?")))

    def test_a_second_reconciler_cannot_share_the_state_directory(self):
        state = self.root / "state"
        state.mkdir()
        with try_file_lock(state / "reconciler.lock"):
            with self.assertRaisesRegex(ReconcilerError, "Another reconciler"):
                self.reconciler(FakeAPI([], {})).run(Event(), once=True)
        self.assertEqual(self.reconciler(FakeAPI([], {})).run(Event(), once=True)["errors"], [])

    def test_live_status_requires_the_adopted_process_and_a_clean_pass(self):
        reconciler = self.reconciler(FakeAPI([], {}))
        cutoff = datetime.now(UTC)
        samples = []

        def pass_result():
            reconciler.heartbeat(force=True)
            samples.append(reconcile_status(reconciler.state, since=cutoff))
            return {"errors": ["failed"] if len(samples) <= 3 else []}

        def wait(_interval):
            samples.append(reconcile_status(reconciler.state, since=cutoff))
            return len(samples) == 6

        with patch.object(reconciler, "run_pass", side_effect=pass_result):
            reconciler.run(SimpleNamespace(wait=wait))
        self.assertIn("No clean reconciler pass", samples[0]["errors"][0])
        self.assertEqual(samples[3]["reconciler"]["consecutive_failures"], 2)
        self.assertTrue(samples[-1]["ok"])
        self.assertFalse(reconcile_status(reconciler.state)["ok"])

    def test_status_checks_revision_start_time_and_scheduled_failure(self):
        reconciler = self.reconciler(FakeAPI([], {}))

        def wait(_interval):
            self.assertFalse(reconcile_status(reconciler.state, since=datetime.now(UTC))["ok"])
            with patch("phalanx.reconciler_status.client_identity", return_value={"package": "new"}), \
                    patch("phalanx.reconciler_status.windows_task_result", return_value=1):
                status = reconcile_status(reconciler.state, windows_task="Reconciler")
            self.assertFalse(status["ok"])
            self.assertIn("does not match", status["errors"][0])
            self.assertIn("0x00000001", status["errors"][-1])
            return True

        reconciler.run(SimpleNamespace(wait=wait))

    def test_killed_lock_owner_does_not_block_the_next_pass(self):
        reconciler = self.reconciler(FakeAPI([], {}))
        reconciler.state.mkdir()
        lock = reconciler.state / "reconciler.lock"
        script = ("import os, sys, time; from pathlib import Path; from phalanx.file_lock import try_file_lock\n"
                  "with try_file_lock(Path(sys.argv[1])) as held:\n"
                  "    assert held\n"
                  "    print(os.getpid(), flush=True)\n"
                  "    time.sleep(600)\n")
        with subprocess.Popen([sys.executable, "-c", script, str(lock)],
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                owner = int(child.stdout.readline())
                with self.assertRaisesRegex(ReconcilerError, "Another reconciler"):
                    reconciler.run(Event(), once=True)
                self.assertIn("state lock is held without a live receipt",
                              reconcile_status(reconciler.state)["errors"][0])
                # In a Windows virtual environment `child` is a launcher that can exit before the
                # interpreter holding the lock. Kill the owner itself; the launcher exits after it.
                os.kill(owner, 9)
                child.wait(timeout=WAIT_SECONDS)
            finally:
                child.kill()
        self.assertTrue(lock.exists())
        self.assertEqual(reconciler.run(Event(), once=True)["errors"], [])

    @unittest.skipUnless(os.name == "nt", "Windows denies reads during a replacement")
    def test_receipt_readers_wait_out_a_replacement(self):
        from phalanx.windows_reconciler import close, receipt_process

        state = self.root / "state"
        state.mkdir()
        receipt = PassReceipt(state)
        read_text = Path.read_text
        denied = []

        def deny_first_read(path, *args, **kwargs):
            if path == receipt.path and not denied:
                denied.append(path)
                raise PermissionError(13, "Permission denied")
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", deny_first_read):
            self.assertIn(f"PID {os.getpid()}", holder_description(state))
            denied.clear()
            self.assertEqual(reconcile_status(state)["reconciler"], receipt.data)
            denied.clear()
            handle = receipt_process(receipt.path)
            self.assertTrue(handle)
            close(handle)
        with patch.object(Path, "read_text", side_effect=PermissionError(13, "Permission denied")), \
                patch("phalanx.reconciler_status.sleep") as pause:
            self.assertIn("Cannot read reconciler status", reconcile_status(state)["errors"][0])
        self.assertEqual(pause.call_count, 20)

    @unittest.skipUnless(os.name == "nt", "Windows launcher and job lifetime")
    def test_windows_launcher_stops_process_tree_and_allows_immediate_restart(self):
        from phalanx.windows_reconciler import close, open_process, wait

        state = self.root / "state"
        log = self.root / "passes.log"
        ready = self.root / "processes.json"
        worker = self.root / "worker.py"
        worker.write_text(
            """
import json, os, subprocess, sys
from pathlib import Path
from threading import Event
from phalanx.reconciler import Reconciler

state, log, ready = map(Path, sys.argv[1:])
reconciler = Reconciler({}, state, None, github_token="fixture")

def run_pass():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    reconciler.pass_receipt.heartbeat()
    pending = ready.with_suffix(".tmp")
    pending.write_text(json.dumps([os.getpid(), child.pid]))
    pending.replace(ready)
    return {"errors": []}

reconciler.run_pass = run_pass
reconciler.run(Event(), log=log)
""", encoding="utf-8")
        launcher = self.root / "launcher.py"
        launcher.write_text(
            "import subprocess, sys\n"
            "from phalanx.windows_reconciler import contain_reconciler\n"
            "contain_reconciler()\n"
            "raise SystemExit(subprocess.call(sys.argv[1:]))\n", encoding="utf-8")
        python = sys._base_executable
        launch = [python, str(launcher), sys.executable, str(worker), str(state), str(log), str(ready)]
        wrapper = self.root / "scheduled.cmd"
        wrapper.write_text(f"@{subprocess.list2cmdline(launch)}\n", encoding="utf-8")
        commands = (launch, [os.environ["COMSPEC"], "/d", "/c", str(wrapper)], launch)
        for index, command in enumerate(commands):
            with self.subTest(launch_number=index + 1):
                ready.unlink(missing_ok=True)
                cutoff = datetime.now(UTC)
                with subprocess.Popen(command) as parent:
                    handles = []
                    try:
                        deadline = monotonic() + WAIT_SECONDS
                        while not ready.exists() and parent.poll() is None and monotonic() < deadline:
                            sleep(0.05)
                        worker_pid, child_pid = json.loads(ready.read_text())
                        for pid in (worker_pid, child_pid):
                            handle = open_process(0x100000, False, pid)
                            self.assertTrue(handle, f"Could not open PID {pid}")
                            handles.append(handle)
                        # A live orphan would hold the lock even if the configured log is unusable.
                        contender = Reconciler({}, state, None, github_token="fixture")
                        revision = read_receipt(state / "reconciler-status.json")["client"]["fingerprint"]
                        with self.assertRaisesRegex(ReconcilerError, f"PID {worker_pid}.*{revision}"):
                            contender.run(Event(), log=self.root)
                        status = reconcile_status(state, since=cutoff)
                        while not status["ok"] and monotonic() < deadline:
                            sleep(0.05)
                            status = reconcile_status(state, since=cutoff)
                        self.assertTrue(status["ok"], status["errors"])
                        parent.kill()
                        for handle in handles:
                            self.assertEqual(wait(handle, WAIT_SECONDS * 1000), 0)
                        with try_file_lock(state / "reconciler.lock") as unlocked:
                            self.assertTrue(unlocked)
                        log.unlink()
                    finally:
                        parent.kill()
                        for handle in handles:
                            close(handle)

    def test_the_owner_hears_about_each_flag_once(self):
        api = FakeAPI([], {})
        flag = {"kind": "no_live_captain", "item_id": "", "execution_id": "", "captain_id": "",
                "reason": "No Captain", "recovery": "Start one", "first_seen": "t", "notify_owner": True,
                "source": "server"}
        api.flags = [flag, dict(flag, kind="head_drift", notify_owner=False)]
        sent, failing = [], [True]

        def notify(event):
            if failing.pop():
                raise OSError("unavailable")
            sent.append(event)
        reconciler = self.reconciler(api, notify=notify)
        self.assertEqual(len(reconciler.run_pass()["errors"]), 1)
        failing.append(False)
        reconciler.run_pass()
        reconciler.run_pass()
        self.assertEqual(sent, [{"event": "flag", **flag}])

    def test_owner_cleanup_refusals_are_left_to_the_digest(self):
        api = FakeAPI([], {})
        refusal = {"kind": "orphan_session", "item_id": "", "execution_id": "", "captain_id": "",
                   "session_id": "retired", "reason": "Session retired archive refused: Creator only",
                   "recovery": "Ask the owner", "first_seen": "t", "notify_owner": True, "source": "server"}
        blocked = dict(refusal, session_id="blocked", reason="Session blocked archive refused: Worktree is dirty",
                       first_seen="later")
        api.flags = [refusal, blocked]
        sent = []
        reconciler = self.reconciler(api, notify=sent.append)

        reconciler.notify_owner()
        reconciler.notify_owner()

        self.assertEqual(sent, [{"event": "flag", **blocked}])
        self.assertEqual(api.flags, [refusal, blocked])

    def test_a_failing_owner_notification_does_not_block_later_flags(self):
        api = FakeAPI([], {})
        first = {"kind": "no_live_captain", "item_id": "", "execution_id": "", "captain_id": "",
                 "reason": "No Captain", "recovery": "Start one", "first_seen": "t", "notify_owner": True,
                 "source": "server"}
        api.flags = [first, dict(first, kind="captain_session", captain_id="second")]
        attempts = []

        def notify(event):
            attempts.append(event["kind"])
            if event["kind"] == "no_live_captain":
                raise OSError("unavailable")
        reconciler = self.reconciler(api, notify=notify)
        errors = reconciler.run_pass()["errors"]
        self.assertEqual(len(errors), 1)
        self.assertIn("unavailable", errors[0])
        self.assertEqual(len(reconciler.run_pass()["errors"]), 1)
        self.assertEqual(attempts, ["no_live_captain", "captain_session", "no_live_captain"])

    def test_an_unpublished_branch_is_checked_against_its_base(self):
        merged, ahead, missing = "a" * 32, "b" * 32 + "--check-branch", "three"
        self.repository({
            f"phalanx/{digest(merged)}": False,
            f"phalanx/check-branch-{digest(ahead)[:12]}": True,
        })
        self.github["repo"] = FakeGitHub()
        api = FakeAPI([execution(merged), execution(ahead), execution(missing)],
                      {"repo": "git@github.com:Example/Repo.git"})
        result = self.reconciler(api).run_pass()
        self.assertEqual(result["errors"], [])
        self.assertEqual([(item, body.get("merged_branch", False), "pr" in body) for item, body in api.posts],
                         [(merged, True, False), (ahead, False, False), (missing, False, False)])

    def test_a_merged_pr_found_by_branch_is_observed_exactly(self):
        self.config["repositories"] = {"repo": {"base_branch": "main"}}
        branch = item_branch("one")
        # The list endpoint leaves merged and mergeable unset.
        self.github["repo"] = FakeGitHub(
            [pull_request(HEAD, branch, state="closed", merged=True, mergeable=None)],
            listed=[pull_request(HEAD, branch, state="closed", merged=None, mergeable=None)])
        api = FakeAPI([execution("one")], {"repo": "https://github.com/example/repo"})
        self.assertEqual(self.reconciler(api).run_pass()["errors"], [])
        (_, body), = api.posts
        self.assertEqual((body["pr"]["state"], body["pr"]["merged"]), ("closed", True))

    def test_a_checkout_of_another_repository_is_refused(self):
        checkout, _ = self.repository({})
        git(checkout, "remote", "set-url", "origin", "https://github.com/example/other.git")
        self.github["repo"] = FakeGitHub()
        api = FakeAPI([execution("one")], {"repo": "https://github.com/example/repo"})
        result = self.reconciler(api).run_pass()
        self.assertEqual(api.posts, [])
        self.assertIn("is not a checkout of the registered remote", result["errors"][0])

    def test_local_checks_verify_the_origin_again_before_preparing_files(self):
        branch = item_branch("one")
        checkout, heads = self.repository({branch: True})
        remote = "https://github.com/example/repo"
        reconciler = self.reconciler(FakeAPI([], {}))
        reconciler.checkout("repo", remote, {})
        git(checkout, "remote", "set-url", "origin", "https://github.com/example/other")
        with self.assertRaisesRegex(ReconcilerError, "does not match the registered remote"):
            reconciler.run_checks(checkout.resolve(), heads[branch], [])
        self.assertEqual(len(git(checkout, "worktree", "list").splitlines()), 1)

    def test_local_checks_run_once_per_head_and_report_failures(self):
        branch = item_branch("one")
        checkout, heads = self.repository({branch: True})
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"version": 1, "repositories": {"repo": {
            "local_checks": [
                {"name": "fail", "argv": [sys.executable, "-c", "import sys; print('broken'); sys.exit(3)"]},
            ],
            "draft_checks": None, "ready_checks": None,
        }}}))
        self.config["validation_policy"] = str(policy)
        self.github["repo"] = FakeGitHub([pull_request(heads[branch], branch, draft=True)])
        api = FakeAPI([execution("one")], {"repo": "https://github.com/example/repo"})
        reconciler = self.reconciler(api)
        heartbeats = Event()
        original_call = api.call

        def call(path, body=None):
            result = original_call(path, body)
            if sum(route.endswith("/heartbeat") for route in api.calls) >= 4:
                heartbeats.set()
            return result

        def check(*args):
            self.assertTrue(heartbeats.wait(WAIT_SECONDS))
            return run_check(*args)

        with patch("phalanx.reconciler.HEARTBEAT_SECONDS", 0.01), \
                patch.object(api, "call", side_effect=call), \
                patch("phalanx.reconciler.run_check", side_effect=check):
            self.assertEqual(reconciler.run_pass()["checked"], 1)
        # The pass heartbeats once up front; the rest came while the check waited.
        self.assertGreater(sum(call.endswith("/heartbeat") for call in api.calls), 3)
        (_, observed), = api.posts
        self.assertEqual(observed["pr"]["head_sha"], heads[branch])
        checked, = api.local_checks
        self.assertEqual(checked["head"], heads[branch])
        failure, = checked["failures"]
        self.assertTrue(failure.startswith("fail: Exited with status 3"))
        self.assertIn("broken", failure)
        self.assertFalse((self.root / "state" / "checks" / heads[branch][:16]).exists())
        self.assertEqual(git(checkout, "worktree", "list", "--porcelain").count("worktree "), 1)

        api.checked = True
        self.assertEqual(reconciler.run_pass()["checked"], 0)
        self.assertEqual((len(api.posts), len(api.local_checks)), (2, 1))

    def test_interrupted_check_retries_without_a_partial_result_or_worktree(self):
        branch = item_branch("one")
        checkout, heads = self.repository({branch: True})
        policy = self.root / "policy.json"
        policy.write_text(json.dumps({"version": 1, "repositories": {"repo": {
            "local_checks": [{"name": "check", "argv": [sys.executable, "-c", "pass"]}],
            "draft_checks": None, "ready_checks": None,
        }}}))
        self.config["validation_policy"] = str(policy)
        self.github["repo"] = FakeGitHub([pull_request(heads[branch], branch, draft=True)])
        api = FakeAPI([execution("one")], {"repo": "https://github.com/example/repo"})
        reconciler = self.reconciler(api)
        with patch("phalanx.reconciler.run_check", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                reconciler.run(Event(), once=True)
        self.assertEqual(api.local_checks, [])
        self.assertEqual(git(checkout, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(reconciler.run(Event(), once=True)["errors"], [])
        self.assertEqual(len(api.local_checks), 1)


class FlakyResolutionCandidatesTest(SharedServerFixture, unittest.TestCase):
    def test_filtered_pass_matches_full_history_and_finds_new_closures_after_restart(self):
        api = APIClient(self.url, RUNNER)
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "repo", "remote": "https://github.com/example/repo"})[0], 200)
        now = datetime.now(UTC)
        cutoff = now - WINDOW
        merge_flag = flag_kind("repo", "merge")
        report_flag = flag_kind("repo", "report")
        edge_flag = flag_kind("repo", "edge")
        primary = "https://github.com/example/repo/pull/7"

        def completed(goal, stamp, *, merged=False, flag=None):
            code, item = self.request("/v1/items", OWNER, {
                "repository_id": "repo", "goal": goal, "target": "checked_in" if merged else "report"})
            self.assertEqual(code, 201, item)
            row = item["execution"]
            output = {"reference": "/v1/report", "draft_revision": None}
            if flag:
                output["resolved_flaky_flag"] = flag
            if merged:
                output = {"url": primary, "revision": {"head": HEAD, "base": BASE},
                          "merge_commit": OTHER, "merged_at": stamp.isoformat()}
            state = dict(row["state"], stage="delivery" if merged else "report_storage",
                         status="completed", final_output=output)
            if merged:
                state["primary_pr"] = primary
            with write_transaction(self.path) as db:
                db.execute("UPDATE executions SET state_json=?,updated_at=? WHERE id=?",
                           (json.dumps(state), stamp.isoformat(timespec="microseconds"), row["id"]))
            return row["id"]

        merged_at = now - timedelta(hours=3)
        report_at = now - timedelta(hours=2)
        completed(f"Fix {merge_flag}", merged_at, merged=True)
        completed(f"Resolve {report_flag}", report_at, flag=report_flag)
        completed(f"Resolve {edge_flag}", cutoff, flag=edge_flag)
        completed(f"Ignore a nonmatching goal even with {report_flag}x", now)
        source = completed("Unrelated closed work", now)
        with write_transaction(self.path) as db:
            db.executemany("""INSERT INTO executions(id,item_id,version,state_json,created_at,updated_at,queue_repository)
                SELECT ?,item_id,version,state_json,created_at,updated_at,queue_repository FROM executions WHERE id=?""",
                           [(f"{index:032x}", source) for index in range(400)])

        sizes = []

        def read_body(response):
            data = response.read()
            sizes.append(len(data))
            return data

        def unfiltered(call, kind, **filters):
            for row in iter_executions(call, kind):
                if datetime.fromisoformat(row["closed_at"]) <= cutoff:
                    break
                yield row

        with TemporaryDirectory() as root:
            config = {"reconciler_id": "r", "repositories": {"repo": {"base_branch": "main"}}}
            reconciler = Reconciler(config, root, api, github_token="t")
            for test in ("merge", "report", "edge"):
                reconciler.ledger.record("repo", test, "writer_signal", primary, "failed", merged_at)
            reconciler.ledger.save()
            with patch("phalanx.reconciler.datetime", wraps=datetime) as clock, \
                    patch("phalanx.api_client._read_body", side_effect=read_body):
                clock.now.return_value = now
                with patch("phalanx.reconciler.iter_executions", side_effect=unfiltered):
                    baseline = reconciler.flaky_resolutions({})
                before = len(sizes), sum(sizes)
                sizes.clear()
                filtered = reconciler.flaky_resolutions({})
                after = len(sizes), sum(sizes)
                self.assertEqual(baseline, {("repo", merge_flag): (merged_at.isoformat(), False),
                                            ("repo", report_flag): (report_at.isoformat(), True)})
                self.assertEqual(filtered, baseline)
                self.assertEqual((before[0], after[0]), (5, 1))
                self.assertLess(after[1], before[1] // 10)
                print(f"Flaky-resolution discovery: {before[0]} GETs / {before[1]} bytes before; "
                      f"{after[0]} GETs / {after[1]} bytes after")

                completed(f"Resolve {edge_flag}", now, flag=edge_flag)
                restarted = Reconciler(config, root, api, github_token="t")
                restarted.ledger = Ledger.load(restarted.ledger.path)
                self.assertEqual(restarted.flaky_resolutions({}),
                                 {**baseline, ("repo", edge_flag): (now.isoformat(), True)})


class DeploymentCandidatesTest(SharedServerFixture, unittest.TestCase):
    def test_deployment_candidates_filter_before_paging_and_can_restart(self):
        api = APIClient(self.url, RUNNER)
        for repo in ("repo", "other"):
            self.assertEqual(self.request("/v1/repositories", OWNER, {
                "id": repo, "remote": f"https://github.com/example/{repo}"})[0], 200)
        now = datetime.now(UTC)
        cutoff = (now - DEPLOYMENT_WINDOW).isoformat(timespec="microseconds")
        recent = now.isoformat(timespec="microseconds")
        check = "Deploy + production / US"

        def completed(goal, *, repository="repo", branch=None, stamp=recent, checks=()):
            request = {"repository_id": repository, "goal": goal, "target": "checked_in"}
            if branch is not None:
                request["target_branch"] = branch
            code, item = self.request("/v1/items", OWNER, request)
            self.assertEqual(code, 201, item)
            row = item["execution"]
            primary = f"https://github.com/example/{repository}/pull/7"
            state = dict(row["state"], stage="delivery", status="completed", primary_pr=primary,
                         final_output={"url": primary, "revision": {"head": HEAD, "base": BASE},
                                       "merge_commit": OTHER})
            with write_transaction(self.path) as db:
                db.execute("UPDATE executions SET state_json=?,updated_at=? WHERE id=?",
                           (json.dumps(state), stamp, row["id"]))
                for i, name in enumerate(checks):
                    at = (now + timedelta(seconds=i)).isoformat(timespec="microseconds")
                    db.execute("""INSERT INTO github_observations
                        (execution_id,pr_url,head_sha,digest,version,observed_at,last_observed_at,observation_json)
                        VALUES (?,?,?,?,?,?,?,?)""",
                               (row["id"], primary, HEAD, str(i), row["version"], at, at, json.dumps({
                                   "deployment": {"state": "deployed", "check_name": name, "commit": OTHER}})))
            return row["id"]

        one = completed("This exact check is pending")
        two = completed("Latest check changed", branch="main", checks=(check, check.lower()))
        completed("Latest check succeeded", checks=(check.lower(), check))
        completed("Different branch", branch="release")
        completed("Different repository", repository="other")
        completed("At the cutoff", stamp=cutoff)
        path = "/v1/operator/deployment-candidates?" + urlencode({
            "repository": "repo", "base_branch": "main", "check_name": check,
            "closed_after": cutoff, "limit": 1})
        self.assertEqual(self.get(path, "invalid")[0], 401)
        first = api.call(path)
        expected = sorted([one, two], reverse=True)
        self.assertEqual([row["id"] for row in first["items"]], expected[:1])
        later = completed("Arrived behind the current pass", stamp=(now + timedelta(seconds=1)).isoformat())
        second = api.call(path + "&" + urlencode({"cursor": first["next_cursor"]}))
        self.assertEqual(([row["id"] for row in second["items"]], second["next_cursor"]), (expected[1:], None))
        restarted = api.call(path.replace("limit=1", "limit=100"))
        self.assertEqual([row["id"] for row in restarted["items"]], [later, *expected])
        changed_query = path.replace("base_branch=main", "base_branch=release")
        self.assertEqual(self.get(changed_query + "&" + urlencode({"cursor": first["next_cursor"]}), RUNNER)[0], 400)

    def test_old_failures_stay_flagged_until_a_later_commit_on_their_branch_passes(self):
        now = datetime.now(UTC)
        old = (now - 3 * DEPLOYMENT_WINDOW).isoformat(timespec="microseconds")
        fix = "f" * 40
        conclusions, histories, pulls, rows = {}, {}, {}, {}
        for name, repo, branch, merge in (
                ("one", "repo", None, "1" * 40), ("two", "other", "main", "2" * 40),
                ("release", "repo", "release", "3" * 40)):
            self.assertEqual(self.request("/v1/repositories", OWNER, {
                "id": repo, "remote": f"https://github.com/example/{repo}"})[0], 200)
            request = {"repository_id": repo, "goal": name, "target": "checked_in"}
            if branch:
                request["target_branch"] = branch
            code, item = self.request("/v1/items", OWNER, request)
            self.assertEqual(code, 201, item)
            number = len(rows) + 1
            primary = f"https://github.com/example/{repo}/pull/{number}"
            state = dict(item["execution"]["state"], stage="delivery", status="completed", primary_pr=primary,
                         final_output={"url": primary, "revision": {"head": HEAD, "base": BASE}, "merge_commit": merge})
            with write_transaction(self.path) as db:
                db.execute("UPDATE executions SET state_json=?,updated_at=? WHERE id=?",
                           (json.dumps(state), old, item["execution"]["id"]))
                db.execute("""INSERT INTO github_observations
                    (execution_id,pr_url,head_sha,digest,version,observed_at,last_observed_at,observation_json)
                    VALUES (?,?,?,?,?,?,?,?)""",
                           (item["execution"]["id"], primary, HEAD, "seed", item["execution"]["version"], old, old,
                            json.dumps({"deployment": {"state": "failed", "check_name": "Tests", "commit": merge}})))
            rows[name] = item["execution"]["id"]
            conclusions[merge] = "failure"
            histories.setdefault(repo, []).insert(0, merge)
            pulls.setdefault(repo, []).append(replace(
                pull_request(HEAD, item_branch(item["id"]), state="closed"), number=number, url=primary, merged=True,
                merge_commit_sha=merge, merged_at=old, base_ref=branch or "main"))

        def github(owner, repo, token):
            client = FakeGitHub(pulls[repo])
            client.get_commit_checks = lambda sha, **kw: CommitChecks(sha, ({
                "id": 2, "name": "Tests", "head_sha": sha, "status": "completed",
                "conclusion": conclusions[sha]},), ())
            client.get_recent_first_parents = lambda branch: tuple(histories[repo])
            client.is_on_branch = lambda sha, later: True
            return client

        api = APIClient(self.url, RUNNER)
        mapping = {"base_branch": "main", "post_merge_check": "Tests"}
        config = {"base_url": self.url, "reconciler_id": "local", "repositories": {"repo": mapping, "other": mapping}}
        with TemporaryDirectory() as root:
            reconciler = Reconciler(config, Path(root), api, github_token="token", github_client=github)

            def failures():
                result = reconciler.run_pass()
                self.assertEqual(result["errors"], [])
                flags = self.get("/v1/flags", OWNER)[1]["flags"]
                names = {row: name for name, row in rows.items()}
                return result["observed"], {names[flag["execution_id"]] for flag in flags
                                            if flag["kind"] == "deployment_failed"}

            self.assertEqual(failures(), (2, {"one", "two", "release"}))
            # A pass in one repository clears neither the other repository nor another branch.
            histories["repo"].insert(0, fix)
            conclusions[fix] = "success"
            self.assertEqual(failures(), (2, {"two", "release"}))
            self.assertEqual(failures(), (1, {"two", "release"}))
        recorded = {row["id"]: row["deployment"] for row in api.call("/v1/operator/executions?kind=closed")["items"]}
        self.assertEqual(recorded[rows["one"]], {
            "commit": "1" * 40, "check_name": "Tests", "state": "deployed", "recovered_by": fix})
        self.assertEqual(recorded[rows["two"]]["state"], "failed")


if __name__ == "__main__":
    unittest.main()
