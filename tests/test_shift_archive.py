from collections import Counter
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from shutil import copytree
import subprocess
import unittest
from unittest import mock

from phalanx import shift, shift_archive, workspaces
from phalanx.api_client import APIClient
from phalanx.flag_actions import required_flag_actions
from phalanx.work_cli import credential

from fixtures import OWNER, SharedServerFixture, git, serve_origin_locally, write_transaction
from shift_fixtures import ShiftRepositoryFixture


class CleanupHandoffTest(unittest.TestCase):
    def test_owner_digest_separates_unsafe_sessions_and_reconciles_native_archives(self):
        safe, dirty, open_pr, archived, unknown = [
            f"6a84f054-0000-4000-8000-{n:012d}" for n in range(5)]
        records = {session: {"session_id": session, "outcome": "refused", "reason": "Only the creator may archive"}
                   for session in (safe, dirty, open_pr, unknown)}
        records[safe]["reason"] = "Creator only"
        records[archived] = {"session_id": archived, "outcome": "blocked",
                             "reason": "Use the registered writer's --item for its archive check"}

        def api(route, *, method="GET", body=None):
            if route == "/v1/flags":
                return {"flags": [{"source": "server", "kind": "orphan_session", "session_id": session,
                                   "reason": f"Session {session} archive {record['outcome']}: {record['reason']}"}
                                  for session, record in records.items() if record["outcome"] != "archived"]}
            if route.startswith("/v1/session-archives?"):
                return {"record": records[route.split("=")[1]], "active": False, "writers": []}
            self.assertEqual((route, method), ("/v1/session-archives", "PUT"))
            records[body["session_id"]] = body
            return body

        inventory = [{"session_id": session, "state": "eligible", "evidence": "Exact native session ended",
                      "open_pr": session == open_pr, "session_url": f"ghapp://sessions/{session}",
                      **({"worktree": str(Path.cwd())} if session == dirty else {"no_worktree": True})}
                     for session in (safe, dirty, open_pr)]
        inventory.append({"session_id": archived, "state": "archived", "evidence": "Native archive confirmed"})
        self.assertEqual([action["flag"]["session_id"] for action in
                          required_flag_actions(api("/v1/flags")["flags"], [], "captain")], [archived])
        with mock.patch.object(shift_archive, "_archive_preservation",
                               side_effect=workspaces.WorkspaceError("Worktree has local changes")), \
                mock.patch.object(shift_archive, "repository_remotes", return_value={}), \
                mock.patch.object(shift_archive, "verify_registered_origin"):
            kwargs = (api, {"runtime": "copilot-app"}, {}, "captain", inventory)
            first = shift_archive.owner_cleanup_digest(*kwargs)
            repeat = shift_archive.owner_cleanup_digest(*kwargs, previous_revision=first["revision"])
        self.assertEqual(first["reconciled"], [archived])
        self.assertEqual([entry["session_id"] for entry in first["digest"]["eligible"]], [safe])
        self.assertEqual([entry["session_id"] for entry in first["digest"]["held"]], [dirty, open_pr, unknown])
        self.assertIsNone(repeat["digest"])
        self.assertEqual(required_flag_actions(api("/v1/flags")["flags"], [], "captain"), [])

    def test_archive_check_retries_transient_failures_without_recording_a_blocker(self):
        status = {"record": None, "active": False, "writers": []}
        timeout = workspaces.WorkspaceError("Git fetch timed out")
        timeout.__cause__ = subprocess.TimeoutExpired("git", 60)
        with mock.patch.object(shift_archive, "archive_status", return_value=status) as refreshed, \
                mock.patch.object(shift_archive, "archive_result") as receipt, \
                mock.patch.object(shift_archive, "_check_preservation", side_effect=[
                    workspaces.WorkspaceError("Cannot acquire lock at workspace"), timeout, {"can_archive": True},
                ]), mock.patch.object(shift_archive, "sleep") as wait:
            result = shift_archive.archive_check(None, {}, {}, "worker", "captain")
        self.assertTrue(result["can_archive"])
        self.assertEqual(refreshed.call_count, 3)
        self.assertEqual(wait.call_args_list, [mock.call(1), mock.call(2)])
        receipt.assert_not_called()

    def test_following_lineage_anchor_does_not_skip_a_predecessor(self):
        def api(route):
            number = int(route.rsplit("/", 1)[-1])
            return {"id": str(number), "parent_id": str(number + 1) if number < 12 else None,
                    "cleanup_pending": 1, "state": "ended", "session_ref": f"chat-{number}",
                    "ended_writers": []}

        first = shift_archive.cleanup_handoff(api, "0")
        second = shift_archive.cleanup_handoff(api, first["next_lineage_anchor"])
        self.assertEqual([row["captain_id"] for row in first["predecessor_cleanup"] +
                          second["predecessor_cleanup"]], [str(i) for i in range(1, 13)])
        self.assertEqual(second["predecessor_cleanup"][0]["state"], "native_authority_required")
        self.assertIsNone(second["next_lineage_anchor"])


class ArchiveRegistrationTest(unittest.TestCase):
    def test_archive_refreshes_new_registrations_and_reports_missing_ones(self):
        registered = [{"id": "repo", "remote": "https://example.test/repo"}]

        def api(route, body=None, **options):
            if route == "/v1/repositories":
                return list(registered)
            if route.startswith("/v1/session-archives?"):
                return {"record": None, "active": False, "writers": []}
            if route == "/v1/items/item":
                return {"repository_id": "new", "execution": {"state": {"status": "queued"}}}
            if route == "/v1/session-archives":
                return body
            self.fail(f"Unexpected route {route}")

        config = {"session_workspace": "workspace", "worktrees": "worktrees",
                  "repositories": {"repo": {"checkout": "checkout", "base_branch": "main"}}}
        with mock.patch.object(shift_archive, "WorkspaceManager") as manager:
            with mock.patch.object(shift, "WorkspaceManager", manager):
                shift.pickup_scope(api, {"repositories": ["repo"]}, config)
            config["repositories"]["new"] = config["repositories"]["repo"]
            manager.return_value.inspect.side_effect = workspaces.WorkspaceError("live inspection reached")
            missing = shift_archive.archive_check(api, config, {"repositories": ["new"]}, "session", "creator", item_id="item")
            self.assertFalse(missing["can_archive"])
            self.assertEqual(missing["reason"], "Repository new is not registered")
            manager.return_value.inspect.assert_not_called()
            registered.append({"id": "new", "remote": "https://example.test/new"})
            recovered = shift_archive.archive_check(api, config, {"repositories": ["new"]}, "session", "creator", item_id="item")
            self.assertFalse(recovered["can_archive"])
            self.assertEqual(recovered["reason"], "live inspection reached")
            manager.return_value.inspect.assert_called_once_with("item", read_only=False)

    def test_admitted_registered_repository_needs_runner_mapping_not_charter_listing(self):
        registered = [{"id": "admitted", "remote": "https://example.test/admitted"}]
        config = {"worktrees": "worktrees", "repositories": {}}

        def api(route, body=None, **options):
            if route == "/v1/repositories":
                return list(registered)
            if route.startswith("/v1/session-archives?"):
                return {"record": None, "active": False, "writers": []}
            if route == "/v1/items/item":
                return {"repository_id": "admitted", "execution": {"state": {"status": "queued"}}}
            if route == "/v1/session-archives":
                return body
            self.fail(f"Unexpected route {route}")

        with mock.patch.object(shift_archive, "WorkspaceManager") as manager:
            manager.return_value.inspect.side_effect = workspaces.WorkspaceError("live inspection reached")
            unmapped = shift_archive.archive_check(api, config, {"repositories": []}, "session", "creator",
                                                   item_id="item")
            self.assertFalse(unmapped["can_archive"])
            self.assertEqual(unmapped["reason"], "Repository admitted has no checkout mapping on this runner")
            manager.assert_not_called()
            config["repositories"]["admitted"] = {"checkout": "checkout", "base_branch": "main"}
            mapped = shift_archive.archive_check(api, config, {"repositories": []}, "session", "creator",
                                                 item_id="item")
            self.assertEqual(mapped["reason"], "live inspection reached")
            manager.assert_called_once_with("checkout", "https://example.test/admitted", "worktrees")


class ShiftArchiveTest(ShiftRepositoryFixture, SharedServerFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.remote = cls.source.parent / "origin.git"
        git(cls.source.parent, "clone", "-q", "--bare", "--shared", str(cls.source), str(cls.remote))

    def prepare_repository(self, root):
        bare, checkout = root / "origin.git", root / "checkout"
        # Archive tests push and delete refs, so each needs its own writable remote.
        copytree(self.remote, bare)
        git(root, "clone", "-q", "--shared", "-b", "main", str(bare), str(checkout))
        return checkout, bare.as_uri()

    def ended_writer(self, *, push=True, session="worker", **options):
        captain = shift.start(self.api, self.charter, "creator", config=self.config)["captain"]["id"]
        item = self.item(**options)
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route, method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": session})
        worktree = Path(launched["worktree"])
        if push:
            git(worktree, "push", "-q", "origin", "HEAD")
        base_url, token = credential(worktree)
        writer_api = APIClient(base_url, token).call
        binding = writer_api("/v1/writer")
        report = "# Finished\n"
        for stage in ("report_drafting", "report_review", "report_storage"):
            self.assertEqual(binding["state"]["stage"], stage, binding["state"])
            body = {"attempt_id": binding["writer"]["attempt_id"], "stage": stage,
                    "expected_version": binding["version"], "outcome": "succeeded",
                    **({"report_markdown": report} if stage == "report_drafting"
                       else {"report_revision": hashlib.sha256(report.encode()).hexdigest()})}
            binding = writer_api(f"/v1/items/{item['id']}/executions/{binding['id']}/result", body=body)
        self.assertEqual(binding["state"]["status"], "completed", binding["state"])
        return captain, item["id"], worktree

    def check_archive(self, item, **options):
        return shift_archive.archive_check(self.api, self.config, self.charter, "worker", "creator",
                                           item_id=item, **options)

    def assert_completed_archive_checks_once(self, item):
        manager = workspaces.WorkspaceManager(
            self.config["repositories"]["github"]["checkout"],
            "https://github.com/example/archive.git", self.config["worktrees"])
        with (mock.patch.object(shift_archive, "_completed_archive_revision",
                                wraps=shift_archive._completed_archive_revision) as revision,
              mock.patch.object(shift_archive, "_archive_preservation",
                                wraps=shift_archive._archive_preservation) as preservation,
              mock.patch.object(workspaces.WorkspaceManager, "inspect_completed",
                                wraps=manager.inspect_completed) as workspace,
              mock.patch.object(self, "api", wraps=self.api) as api):
            checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        revision.assert_called_once()
        preservation.assert_called_once()
        workspace.assert_called_once()
        self.assertFalse(any(call.args[0].startswith("/v1/operator/items")
                             for call in api.call_args_list))
        return checked

    def completed_nondefault_writer(self, *, squash=False, later_integration=False, retain_pr=False,
                                    chartered=True):
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        remote = "https://github.com/example/archive.git"
        local = git(checkout, "remote", "get-url", "origin")
        serve_origin_locally(self, remote, local)
        git(checkout, "remote", "set-url", "origin", remote)
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "github", "remote": remote})[0], 200)
        self.config["repositories"]["github"] = self.config["repositories"]["repo"]
        if chartered:
            self.charter["repositories"].append("github")
        captain = shift.start(self.api, self.charter, "creator", config=self.config)["captain"]["id"]
        item = self.item(repository="github", target="checked_in", target_branch="main")
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}"
        self.api(route + "/writer", method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": "worker"})
        worktree = Path(launched["worktree"])
        branch = "topic/registered-delivery"
        topic_ref = f"refs/heads/{branch}"
        if not retain_pr:
            git(worktree, "branch", "-m", branch)
        (worktree / "delivered.txt").write_text("Delivered change\n", encoding="utf-8")
        git(worktree, "add", "delivered.txt")
        git(worktree, "commit", "-qm", "Delivered change")
        head = git(worktree, "rev-parse", "HEAD")
        git(worktree, "push", "-q", "origin", f"HEAD:{topic_ref}")
        if retain_pr:
            git(checkout, "update-ref", topic_ref, head)
        base_url, token = credential(worktree)
        writer_api = APIClient(base_url, token).call
        binding = writer_api("/v1/writer")
        for fields in ({"candidate": head}, {"reviewed_candidate": head},
                       {"pr_url": "https://github.com/example/archive/pull/7"}):
            binding = writer_api(route + "/result", body={
                "attempt_id": binding["writer"]["attempt_id"], "stage": binding["state"]["stage"],
                "expected_version": binding["version"], "outcome": "succeeded", **fields})
        if later_integration:
            (checkout / "target-only.txt").write_text("Concurrent target change\n", encoding="utf-8")
            git(checkout, "add", "target-only.txt")
            git(checkout, "commit", "-qm", "Concurrent target change")
        base = git(checkout, "rev-parse", "HEAD")
        if squash or later_integration:
            git(checkout, "merge", "--squash", branch)
            git(checkout, "commit", "-qm", "Actual squash merge")
        else:
            git(checkout, "merge", "--ff-only", branch)
        merge = git(checkout, "rev-parse", "HEAD")
        git(checkout, "push", "-q", "origin", "main")
        if later_integration:
            git(worktree, "merge", "--no-ff", "main", "-m", "Later writer integration")
            git(worktree, "push", "-q", "origin", f"HEAD:{topic_ref}")
        self.api(route + "/github-observation", body={
            "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
            "pr": {"number": 7, "state": "closed", "merged": True, "draft": False,
                   "head_ref": branch, "head_sha": head, "base_ref": "main", "base_sha": base,
                   "merge_commit": merge}})
        closed = self.api(f"/v1/items/{item['id']}")
        self.assertEqual(closed["execution"]["state"]["status"], "completed")
        return item["id"], worktree, head

    def test_completed_retained_pr_archive_leaves_other_worktree_and_branch_alone(self):
        item, worktree, head = self.completed_nondefault_writer(retain_pr=True, squash=True)
        checkout = Path(self.config["repositories"]["github"]["checkout"])
        branch = "topic/registered-delivery"
        reserved = git(worktree, "branch", "--show-current")
        other = checkout.parent / "other-worktree"
        git(checkout, "update-ref", f"refs/heads/{branch}", f"{head}~1")
        git(checkout, "worktree", "add", "-q", str(other), branch)
        (other / "keep.txt").write_text("Unrelated local work\n", encoding="utf-8")
        refs = git(checkout, "for-each-ref", "refs/heads", "refs/phalanx")
        registrations = git(checkout, "worktree", "list", "--porcelain")

        self.assert_completed_archive_checks_once(item)
        git(worktree, "push", "-q", "origin", "--delete", branch)
        self.assertTrue(self.check_archive(item)["can_archive"])
        git(worktree, "push", "-q", "origin", f"{head}~1:refs/heads/{branch}")
        blocked = self.check_archive(item)
        self.assertFalse(blocked["can_archive"], blocked)
        self.assertIn(f"not pushed to origin/{branch}", blocked["reason"])

        self.assertEqual(git(checkout, "for-each-ref", "refs/heads", "refs/phalanx"), refs)
        self.assertEqual(git(checkout, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual(git(worktree, "branch", "--show-current"), reserved)
        self.assertEqual((other / "keep.txt").read_text(encoding="utf-8"), "Unrelated local work\n")

    def test_completed_retained_pr_archive_rejects_branch_changed_after_inspection(self):
        item, worktree, _ = self.completed_nondefault_writer(retain_pr=True)
        original = workspaces.WorkspaceManager.inspect_completed

        def inspect_then_switch(manager, *args, **kwargs):
            snapshot = original(manager, *args, **kwargs)
            git(worktree, "switch", "-q", "-c", "topic/unrelated")
            return snapshot

        with mock.patch.object(workspaces.WorkspaceManager, "inspect_completed", inspect_then_switch):
            blocked = self.check_archive(item)
        self.assertFalse(blocked["can_archive"], blocked)
        self.assertIn("changed before archive preservation", blocked["reason"])
        self.assertIn("registration conflicts", self.check_archive(item)["reason"])

    def test_completed_archive_rejects_detach_at_same_head_after_inspection(self):
        item, worktree, _ = self.completed_nondefault_writer()
        original = workspaces.WorkspaceManager.inspect_completed

        def inspect_then_detach(manager, *args, **kwargs):
            snapshot = original(manager, *args, **kwargs)
            git(worktree, "switch", "-q", "--detach")
            return snapshot

        with mock.patch.object(workspaces.WorkspaceManager, "inspect_completed", inspect_then_detach):
            blocked = self.check_archive(item)
        self.assertFalse(blocked["can_archive"], blocked)
        self.assertIn("changed before archive preservation", blocked["reason"])
        self.assertTrue(self.check_archive(item)["can_archive"])

    def test_admitted_registered_repository_outside_charter_keeps_preservation_guards(self):
        item, worktree, _ = self.completed_nondefault_writer(chartered=False)
        self.assertNotIn("github", self.charter["repositories"])
        self.assert_completed_archive_checks_once(item)
        (worktree / "unsaved.txt").write_text("Unsaved work\n", encoding="utf-8")
        dirty = self.check_archive(item)
        self.assertFalse(dirty["can_archive"], dirty)
        self.assertIn("local changes", dirty["reason"])
        git(worktree, "add", "unsaved.txt")
        git(worktree, "commit", "-qm", "Unpushed work")
        unpushed = self.check_archive(item)
        self.assertFalse(unpushed["can_archive"], unpushed)
        self.assertNotIn("charter", unpushed["reason"])
        self.assertEqual(self.api("/v1/session-archives?session_id=worker")["record"]["outcome"], "blocked")

    def test_outside_charter_cleanup_keeps_creator_and_retirement_guards(self):
        captain, item, _ = self.ended_writer()
        self.charter["repositories"] = [repository for repository in self.charter["repositories"]
                                        if repository != "repo"]
        writer = shift_archive.archive_status(self.api, "worker")["writers"][0]
        row = {"session_id": "worker", "creator": "creator", "writer_id": writer["id"],
               "execution_id": writer["execution_id"], "item_id": item}
        with self.assertRaisesRegex(workspaces.WorkspaceError, "exact ended Captain"):
            shift_archive.retirement_batch(self.api, captain, "creator", [row])
        self.retire_captain(captain)
        with self.assertRaisesRegex(workspaces.WorkspaceError, "exact ended Captain"):
            shift_archive.retirement_batch(self.api, captain, "foreign-creator", [row])
        foreign = shift_archive.retirement_batch(self.api, captain, "creator", [{**row, "creator": "successor"}])
        self.assertEqual(foreign["actions"], [])
        owned = shift_archive.retirement_batch(self.api, captain, "creator", [row])
        self.assertEqual(owned["actions"], [{key: row[key] for key in row if key != "creator"}
                                            | {"blocked_reason": None}])
        self.assertTrue(self.check_archive(item)["can_archive"])

    def test_completed_registered_nondefault_archive_uses_delivered_identity(self):
        item, worktree, head = self.completed_nondefault_writer()
        mapping = self.config["repositories"]["github"]
        manager = workspaces.WorkspaceManager(mapping["checkout"], "https://github.com/example/archive.git",
                                               self.config["worktrees"])
        # Reproduce the original rejection; preparation and recovery must retain it.
        with self.assertRaisesRegex(workspaces.WorkspaceError, "registration conflicts"):
            manager.inspect(item)
        with self.assertRaisesRegex(workspaces.WorkspaceError, "registration conflicts"):
            manager.prepare_from_origin(item, branch="main")
        self.assert_completed_archive_checks_once(item)
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)
        self.assertEqual(git(worktree, "branch", "--show-current"), "topic/registered-delivery")
        self.assertIsNone(self.api("/v1/session-archives?session_id=worker")["record"])

    def test_completed_archive_accepts_pushed_later_integration_exact_actual_merge_tree(self):
        item, worktree, head = self.completed_nondefault_writer(later_integration=True)
        before = self.api(f"/v1/items/{item}")["execution"]
        merge = before["state"]["final_output"]["merge_commit"]
        integration = git(worktree, "rev-parse", "HEAD")
        self.assertEqual(len({head, merge, integration}), 3)
        self.assertNotEqual(git(worktree, "rev-parse", f"{head}^{{tree}}"),
                            git(worktree, "rev-parse", f"{merge}^{{tree}}"))
        self.assertEqual(git(worktree, "rev-parse", f"{integration}^{{tree}}"),
                         git(worktree, "rev-parse", f"{merge}^{{tree}}"))
        mapping = self.config["repositories"]["github"]
        manager = workspaces.WorkspaceManager(mapping["checkout"], "https://github.com/example/archive.git",
                                               self.config["worktrees"])
        with self.assertRaisesRegex(workspaces.WorkspaceError, "delivered head"):
            manager.inspect_completed(item, branch="topic/registered-delivery", head=head)
        refs = git(worktree, "for-each-ref", "--format=%(refname) %(objectname)",
                   "refs/heads", "refs/phalanx")
        remote_refs = git(worktree, "ls-remote", "origin")
        self.assert_completed_archive_checks_once(item)
        self.assertEqual(self.api(f"/v1/items/{item}")["execution"], before)
        self.assertEqual(git(worktree, "for-each-ref", "--format=%(refname) %(objectname)",
                             "refs/heads", "refs/phalanx"), refs)
        self.assertEqual(git(worktree, "ls-remote", "origin"), remote_refs)
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), integration)
        self.assertEqual(git(worktree, "branch", "--show-current"), "topic/registered-delivery")
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertIsNone(self.api("/v1/session-archives?session_id=worker")["record"])

    def test_completed_archive_requires_current_ended_writer_and_delivery(self):
        item, _, _ = self.completed_nondefault_writer(later_integration=True)
        route = f"/v1/items/{item}"
        cases = (
            ("active", "/v1/session-archives?", lambda value: value.update(active=True)),
            ("unbound session", "/v1/session-archives?", lambda value: value.update(writers=[])),
            ("stale execution", "/v1/session-archives?",
             lambda value: value["writers"][0].update(execution_id="old")),
            ("unended", "/v1/session-archives?", lambda value: value["writers"][0].update(ended_at=None)),
            ("wrong primary", route,
             lambda value: value["execution"]["state"].update(primary_pr="https://github.com/example/archive/pull/8")),
            ("wrong repository PR", route,
             lambda value: value["execution"]["state"].update(
                 primary_pr="https://github.com/example/other/pull/7",
                 final_output={**value["execution"]["state"]["final_output"],
                               "url": "https://github.com/example/other/pull/7"})),
            ("wrong output head", route,
             lambda value: value["execution"]["state"]["final_output"]["revision"].update(head="a" * 40)),
            ("missing merge", route,
             lambda value: value["execution"]["state"]["final_output"].update(merge_commit=None)),
            ("forged merge", route,
             lambda value: value["execution"]["state"]["final_output"].update(merge_commit="b" * 40)),
            ("changed target", route, lambda value: value.update(target_branch="release")),
            ("ready only", route,
             lambda value: value["execution"]["state"].update(target="ready_for_check_in")),
            ("draft", route,
             lambda value: value["execution"]["state"].update(publication_mode="draft")),
            ("active delivery", route,
             lambda value: value["execution"]["state"].update(status="running")),
            ("wrong observed PR", "/timeline",
             lambda value: [event["details"]["pr"].update(url="https://github.com/example/archive/pull/8")
                            for event in value if event["event"] == "github_observation"]),
            ("wrong observed branch", "/timeline",
             lambda value: [event["details"]["pr"].update(head_ref="topic/unrelated")
                            for event in value if event["event"] == "github_observation"]),
            ("wrong observed head", "/timeline",
             lambda value: [event["details"]["pr"].update(head_sha="b" * 40)
                            for event in value if event["event"] == "github_observation"]),
            ("missing observed merge", "/timeline",
             lambda value: [event["details"]["pr"].update(merge_commit=None)
                            for event in value if event["event"] == "github_observation"]),
            ("wrong observed target", "/timeline",
             lambda value: [event["details"]["pr"].update(base_ref="release")
                            for event in value if event["event"] == "github_observation"]),
            ("unmerged observation", "/timeline",
             lambda value: [event["details"]["pr"].update(merged=False)
                            for event in value if event["event"] == "github_observation"]),
        )
        for name, match, mutate in cases:
            with self.subTest(case=name):
                def altered_api(path, **kwargs):
                    value = self.api(path, **kwargs)
                    if (path == match or match in ("/timeline",) and path.endswith(match)
                            or match.endswith(("?", "/")) and path.startswith(match)):
                        mutate(value)
                    return value

                checked = shift_archive.archive_check(altered_api, self.config, self.charter,
                                              "worker", "creator", item_id=item)
                self.assertFalse(checked["can_archive"], checked)
        self.assertTrue(self.check_archive(item)["can_archive"])

    def test_archive_uses_historical_execution_of_registered_writer_without_item_argument(self):
        item, _, _ = self.completed_nondefault_writer(later_integration=True)
        route = f"/v1/items/{item}"

        def api(path, **kwargs):
            if path == route:
                original = self.api(path)
                return {**original, "execution": {"id": "newer", "state": {"status": "failed"}}}
            return self.api(path, **kwargs)

        checked = shift_archive.archive_check(api, self.config, self.charter, "worker", "creator")
        self.assertTrue(checked["can_archive"], checked)

        def without_historical_delivery(path, **kwargs):
            value = api(path, **kwargs)
            if path == f"{route}/executions":
                for execution in value:
                    execution["state"]["status"] = "failed"
            return value

        checked = shift_archive.archive_check(
            without_historical_delivery, self.config, self.charter, "worker", "creator")
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("historical writer's delivery", checked["reason"])

    def test_completed_merge_tree_still_requires_pushed_history_and_exact_target_merge(self):
        item, worktree, _ = self.completed_nondefault_writer(later_integration=True, retain_pr=True)
        checkout = Path(self.config["repositories"]["github"]["checkout"])
        topic_ref = "refs/heads/topic/registered-delivery"
        git(worktree, "commit", "--allow-empty", "-qm", "Unpushed identical tree")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not pushed", checked["reason"])
        git(worktree, "push", "-q", "origin", f"HEAD:{topic_ref}")
        self.assertTrue(self.check_archive(item)["can_archive"])
        merge = self.api(f"/v1/items/{item}")["execution"]["state"]["final_output"]["merge_commit"]
        git(checkout, "push", "-q", "--force", "origin", f"{merge}~1:main")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not preserved on the registered origin target", checked["reason"])
        git(checkout, "push", "-q", "origin", f"{merge}:main")
        # A pushed main descendant with different content must not borrow main's current tree.
        (checkout / "unrelated.txt").write_text("Not part of this execution\n", encoding="utf-8")
        git(checkout, "add", "unrelated.txt")
        git(checkout, "commit", "-qm", "Unrelated main change")
        git(checkout, "push", "-q", "origin", "main")
        git(worktree, "merge", "--no-ff", "main", "-m", "Unrelated integration")
        git(worktree, "push", "-q", "origin", f"HEAD:{topic_ref}")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("exact merge tree", checked["reason"])
        self.assertEqual((worktree / "unrelated.txt").read_text(), "Not part of this execution\n")

    def test_completed_archive_accepts_clean_detached_merged_head_only(self):
        item, worktree, head = self.completed_nondefault_writer(squash=True)
        branch = "topic/registered-delivery"
        git(worktree, "switch", "-q", "--detach")
        self.assert_completed_archive_checks_once(item)
        git(worktree, "branch", "-q", "-D", branch)
        git(worktree, "push", "-q", "origin", "--delete", branch)
        self.assert_completed_archive_checks_once(item)
        (worktree / "notes.txt").write_text("Keep local notes\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("local changes", checked["reason"])
        (worktree / "notes.txt").unlink()
        # The squash merge has this tree, but the detached commit itself exists only locally.
        git(worktree, "commit", "--allow-empty", "-qm", "Unpushed detached commit")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not pushed", checked["reason"])
        git(worktree, "switch", "-q", "--detach", head)
        self.assertTrue(self.check_archive(item)["can_archive"])

    def test_completed_archive_blocks_dirty_unpushed_and_different_pushed_heads(self):
        item, worktree, _ = self.completed_nondefault_writer(retain_pr=True)
        (worktree / "notes.txt").write_text("Keep local notes\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("local changes", checked["reason"])
        git(worktree, "add", "notes.txt")
        git(worktree, "commit", "-qm", "Unpublished follow-up")
        self.assertFalse(self.check_archive(item)["can_archive"])
        git(worktree, "push", "-q", "origin", "HEAD:refs/heads/topic/registered-delivery")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("delivered head", checked["reason"])
        self.assertEqual((worktree / "notes.txt").read_text(encoding="utf-8"), "Keep local notes\n")

    def test_completed_archive_retains_remote_registration_and_backlink_guards(self):
        item, worktree, _ = self.completed_nondefault_writer(retain_pr=True)
        checkout = Path(self.config["repositories"]["github"]["checkout"])
        owner = workspaces.owner_ref(worktree)
        reservation = git(checkout, "rev-parse", owner)
        git(checkout, "update-ref", "-d", owner)
        self.assertIn("ownership", self.check_archive(item)["reason"])
        git(checkout, "update-ref", owner, reservation)
        git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        backlink = git_dir / "gitdir"
        original = backlink.read_bytes()
        backlink.write_text(str(checkout / ".git") + "\n", encoding="utf-8")
        self.assertFalse(self.check_archive(item)["can_archive"])
        backlink.write_bytes(original)
        git(checkout, "remote", "set-url", "origin", "https://github.com/example/wrong.git")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("registered remote", checked["reason"])
        git(checkout, "remote", "set-url", "origin", "https://github.com/example/archive.git")
        git(checkout, "config", "extensions.worktreeConfig", "true")
        git(worktree, "config", "--worktree", "remote.origin.url", "https://github.com/example/wrong.git")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertRegex(checked["reason"], "worktree Git configuration sets 'remote.origin.url'")

    def test_completed_archive_fetches_remote_preservation_without_stale_refs(self):
        item, worktree, head = self.completed_nondefault_writer()
        branch = git(worktree, "branch", "--show-current")
        git(worktree, "push", "-q", "origin", "--delete", branch)
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        base = git(worktree, "rev-parse", "HEAD~1")
        git(worktree, "push", "-q", "origin", f"{base}:refs/heads/{branch}")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not pushed", checked["reason"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)

    def test_completed_squash_archive_accepts_deleted_branch_only_at_delivered_head(self):
        item, worktree, head = self.completed_nondefault_writer(squash=True)
        branch = git(worktree, "branch", "--show-current")
        merge = git(worktree, "rev-parse", "origin/main")
        self.assertNotEqual(head, merge)
        git(worktree, "push", "-q", "origin", "--delete", branch)
        git(worktree, "update-ref", "-d", f"refs/remotes/origin/{branch}")
        self.assertIn(head, git(worktree, "rev-list", "HEAD", "--not", "origin/main"))
        self.assert_completed_archive_checks_once(item)
        checked = self.check_archive(item, read_only=True)
        self.assertTrue(checked["can_archive"], checked)

        notes = worktree / "notes.txt"
        notes.write_text("Keep local notes\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("local changes", checked["reason"])
        notes.unlink()

        git(worktree, "push", "-q", "--force", "origin", f"{merge}~1:main")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not preserved on the registered origin target", checked["reason"])
        git(worktree, "push", "-q", "origin", f"{merge}:main")

        git(worktree, "commit", "--allow-empty", "-qm", "Unpushed identical tree")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not pushed", checked["reason"])

    def test_ended_writer_is_discovered_after_item_closes_and_archived_by_creator(self):
        captain, item, _ = self.ended_writer()
        status = shift.status(self.api, self.charter, captain)
        self.assertEqual(status["items"], [])
        listed = next(entry for entry in status["captains"] if entry["id"] == captain)
        self.assertEqual(listed["cleanup_pending"], 1)
        self.assertNotIn("ended_writers", listed)
        owned = status["captain"]
        self.assertEqual([writer["session_id"] for writer in owned["ended_writers"]], ["worker"])
        self.assertEqual(owned["cleanup_pending"], 1)
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        self.assertEqual(checked["session_id"], "worker")
        shift_archive.archive_result(self.api, "worker", "archived", "Archived worker", "creator")
        owned = self.api(f"/v1/captains/{captain}")
        self.assertEqual((owned["ended_writers"], owned["cleanup_pending"]), ([], 0))
        self.assertFalse(self.check_archive(item)["can_archive"])

    def test_retirement_can_reconcile_beyond_a_full_blocked_window(self):
        captain, item, worktree = self.ended_writer()
        route = f"/v1/captains/{captain}"
        with write_transaction(self.path) as db:
            db.execute("""
                WITH RECURSIVE seq(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM seq WHERE n<99)
                INSERT INTO writers (id, execution_id, item_id, captain_id, runtime, nonce, token_digest,
                                     state, session_id, created_at, confirmed_at, ended_at, end_reason, building)
                SELECT printf('old-%03d', n), execution_id, item_id, captain_id, runtime,
                       printf('nonce-%03d', n), printf('digest-%03d', n), state, printf('child-%03d', n),
                       created_at, confirmed_at, ended_at, end_reason, 0
                FROM writers CROSS JOIN seq WHERE session_id='worker'
            """)
            db.execute("""INSERT INTO session_archives
                          SELECT session_id, 'blocked', 'Pending input', 'creator', ended_at
                          FROM writers WHERE id LIKE 'old-%'""")
        self.assertEqual(self.api(route)["ended_writers"][0]["session_id"], "worker")
        shift_archive.archive_result(self.api, "worker", "blocked", "Pending plan", "creator")
        window = self.api(route)["ended_writers"]
        self.assertEqual(len(window), 100)
        self.assertNotIn("worker", [row["session_id"] for row in window])
        status = shift_archive.archive_status(self.api, "worker")
        self.assertEqual(status["record"]["reason"], "Pending plan")
        self.assertEqual(status["writers"][0]["item_id"], item)
        with self.assertRaisesRegex(workspaces.WorkspaceError, "exact ended Captain"):
            shift_archive.retirement_batch(self.api, captain, "creator", [])
        self.retire_captain(captain)
        writer = status["writers"][0]
        inventory = Path(self.config["charter"]).with_name("retirement.json")
        child = {"session_id": "worker", "writer_id": writer["id"],
                 "execution_id": writer["execution_id"], "item_id": item}
        inventory.write_text(json.dumps([{**child, "creator": "creator",
                                         "changed_blocker_at": status["record"]["updated_at"]}]), encoding="utf-8")
        selected = self.shift_cli("retirement-batch", "--captain", captain, "--by", "creator",
                                  "--inventory", str(inventory))
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual(json.loads(selected.stdout)["actions"], [{**child, "blocked_reason": None}])
        self.assertTrue(self.check_archive(item)["can_archive"])
        shift_archive.archive_result(self.api, "worker", "archived", "Native confirmation", "creator")
        self.assertEqual(shift_archive.archive_status(self.api, "worker")["record"]["outcome"], "archived")
        self.assertEqual(self.api(route)["ended_writers"], window)
        self.assertEqual(self.api(route)["cleanup_pending"], 100)
        self.assertTrue(worktree.is_dir())

    def retire_captain(self, captain):
        shift.handoff(self.api, self.charter, captain, "Stop condition met: fixture retirement", "phx shift")
        shift.heartbeat(self.api, self.charter, captain, state="ended")

    def seed_completed_children(self, item, count):
        rows = [{"session_id": f"child-{i:03d}", "writer_id": f"writer-{i:03d}",
                 "execution_id": f"execution-{i:03d}", "item_id": f"{i:032x}", "creator": "creator"}
                for i in range(count)]
        template = self.api(f"/v1/items/{item}")["execution"]["id"]
        seeds = [{**row, "template_item": item, "template_execution": template} for row in rows]
        with write_transaction(self.path) as db:
            db.executemany("""INSERT INTO work_items (id, repository_id, request_json, created_at)
                              SELECT :item_id, repository_id, request_json, created_at
                              FROM work_items WHERE id=:template_item""", seeds)
            db.executemany("""INSERT INTO executions (id, item_id, version, state_json, created_at, updated_at)
                              SELECT :execution_id, :item_id, version,
                                     replace(replace(state_json, :template_item, :item_id),
                                             :template_execution, :execution_id), created_at, updated_at
                              FROM executions WHERE id=:template_execution""", seeds)
            db.executemany("""INSERT INTO reports (execution_id, markdown)
                              SELECT :execution_id, markdown FROM reports WHERE execution_id=:template_execution""",
                           seeds)
            db.executemany("""INSERT INTO writers (id, execution_id, item_id, captain_id, runtime, nonce,
                                                   token_digest, state, session_id, created_at, confirmed_at,
                                                   ended_at, end_reason, building)
                              SELECT :writer_id, :execution_id, :item_id, captain_id, runtime,
                                     'nonce-' || :session_id, 'digest-' || :session_id, state, :session_id,
                                     created_at, confirmed_at, ended_at, end_reason, 0
                              FROM writers WHERE session_id='worker'""", rows)
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        manager = workspaces.WorkspaceManager(checkout, git(checkout, "config", "--get", "remote.origin.url"),
                                               self.config["worktrees"])
        common = manager.verify_checkout()
        head = git(checkout, "rev-parse", "origin/main")
        paths = {row["session_id"]: manager.reserved_location(common, row["item_id"]) for row in rows}
        workspaces.git(checkout, "update-ref", "--stdin", stdin="".join(
            f"create refs/heads/{branch} {head}\ncreate {owner_ref} {head}\n"
            for _, branch, owner_ref in paths.values()))
        for path, branch, _ in paths.values():
            git(checkout, "worktree", "add", "-q", "--", str(path), branch)
        return rows, {session: path for session, (path, _, _) in paths.items()}

    def test_retirement_sweep_drains_eligible_children_across_fresh_windows(self):
        captain, template_item, dirty = self.ended_writer()
        rows, paths = self.seed_completed_children(template_item, 104)
        eligible = {row["session_id"] for row in rows[:101]}
        pending, unrelated, mismatch = rows[101:]
        pending["blocked_reason"] = "Pending plan"
        unrelated["creator"] = "successor"
        mismatch["execution_id"] = "stale-execution"
        paths["worker"] = dirty
        note = dirty / "local-notes.txt"
        note.write_text("Preserve unpublished work\n", encoding="utf-8")
        writer = shift_archive.archive_status(self.api, "worker")["writers"][0]
        rows.append({"session_id": "worker", "creator": "creator", "writer_id": writer["id"],
                     "execution_id": writer["execution_id"], "item_id": template_item})

        unfinished = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, unfinished["id"])
        self.api(f"/v1/items/{unfinished['id']}/executions/{launched['execution_id']}/writer",
                 method="PATCH", body={"captain_id": captain, "writer_id": launched["writer"]["id"],
                                       "session_id": "unfinished"})
        paths["unfinished"] = Path(launched["worktree"])
        rows.append({"session_id": "unfinished", "creator": "creator", "writer_id": launched["writer"]["id"],
                     "execution_id": launched["execution_id"], "item_id": unfinished["id"]})
        self.retire_captain(captain)

        native = {row["session_id"]: row for row in rows}
        confirmations, writes, preservation_checks, windows, batches = {}, [], [], [], []

        def archive_session(session, creator):
            current = native[session]
            self.assertEqual(current["creator"], creator)
            self.assertNotIn(session, confirmations, "native archive was invoked again")
            self.assertNotIn("blocked_reason", current)
            self.assertIn(session, eligible)
            self.assertTrue(paths[session].is_dir())
            confirmations[session] = f"Native runtime confirmed archive of {session}"
            return {"session_id": session, "archived": True, "reason": confirmations[session]}

        def api(route, **kwargs):
            if route == "/v1/session-archives" and kwargs["body"]["outcome"] == "archived":
                body = kwargs["body"]
                self.assertEqual(body["reason"], confirmations[body["session_id"]])
            response = self.api(route, **kwargs)
            if route == f"/v1/captains/{captain}":
                windows.append([row["session_id"] for row in response["ended_writers"]])
            if route == "/v1/session-archives":
                writes.append(kwargs["body"])
            return response

        def sweep_pass():
            pages = [rows[start:start + 37] for start in range(0, len(rows), 37)]
            inventory = [row for page in pages for row in page if row["session_id"] not in confirmations]
            batch = shift_archive.retirement_batch(api, captain, "creator", inventory)
            batches.append(len(batch["actions"]))
            for action in batch["actions"]:
                session = action["session_id"]
                current = native[session]
                self.assertEqual(current["creator"], "creator")
                if action["blocked_reason"]:
                    shift_archive.archive_result(api, session, "blocked", action["blocked_reason"], "creator")
                    continue
                preservation_checks.append(session)
                checked = shift_archive.archive_check(api, self.config, self.charter, session, "creator",
                                                      item_id=action["item_id"])
                if not checked["can_archive"]:
                    continue
                self.assertEqual(action["execution_id"], current["execution_id"])
                self.assertEqual(self.api(f"/v1/items/{action['item_id']}")["execution"]["state"]["status"],
                                 "completed")
                confirmation = archive_session(session, "creator")
                self.assertEqual((confirmation["session_id"], confirmation["archived"]), (session, True))
                receipt = shift_archive.archive_result(api, session, "archived", confirmation["reason"], "creator")
                self.assertEqual((receipt["session_id"], receipt["outcome"]), (session, "archived"))
            return batch

        for _ in range(3):
            stopped = sweep_pass()
            if not stopped["actions"]:
                break
        self.assertEqual(batches, [100, 3, 0])
        self.assertEqual(len(windows[0]), 100)
        self.assertTrue(eligible.difference(windows[0]))
        self.assertEqual(confirmations.keys(), eligible)
        self.assertEqual(Counter(preservation_checks), Counter(eligible | {"worker"}))
        self.assertEqual(Counter(row["session_id"] for row in writes),
                         Counter(eligible | {"worker", pending["session_id"]}))
        before = (confirmations.copy(), writes.copy(), preservation_checks.copy())
        self.assertEqual(sweep_pass(), stopped)
        self.assertEqual((confirmations, writes, preservation_checks), before)
        for session, confirmation in confirmations.items():
            record = shift_archive.archive_status(self.api, session)["record"]
            self.assertEqual((record["session_id"], record["outcome"], record["reason"], record["reported_by"]),
                             (session, "archived", confirmation, "creator"))
        for row in (unrelated, mismatch, rows[-1]):
            self.assertIsNone(shift_archive.archive_status(self.api, row["session_id"])["record"])
        self.assertEqual(stopped["held"][pending["session_id"]], "Pending plan")
        self.assertIn("local changes", stopped["held"]["worker"])
        self.assertIn("still active", stopped["held"]["unfinished"])
        self.assertTrue(all((path / ".git").is_file() for path in paths.values()))
        self.assertEqual(note.read_text(encoding="utf-8"), "Preserve unpublished work\n")

    def test_ignored_build_output_does_not_block_archiving(self):
        _, item, worktree = self.ended_writer()
        (worktree / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        git(worktree, "add", ".gitignore")
        git(worktree, "commit", "-q", "-m", "Ignore build output")
        git(worktree, "push", "-q", "origin", "HEAD")
        cache = worktree / "__pycache__"
        cache.mkdir()
        (cache / "module.pyc").write_bytes(b"build output")
        self.assertTrue(self.check_archive(item)["can_archive"])
        self.assertTrue((cache / "module.pyc").exists())

    def test_completed_rebase_head_does_not_block_clean_linked_worktree(self):
        _, item, worktree = self.ended_writer()
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        (worktree / "README.md").write_text("Topic change\n", encoding="utf-8")
        git(worktree, "commit", "-qam", "Topic change")
        (checkout / "README.md").write_text("Base change\n", encoding="utf-8")
        git(checkout, "commit", "-qam", "Base change")
        git(checkout, "push", "-q", "origin", "main")
        git(worktree, "fetch", "-q", "origin", "main")
        with self.assertRaises(subprocess.CalledProcessError) as conflict:
            git(worktree, "rebase", "origin/main")
        self.assertEqual(conflict.exception.returncode, 1)
        (worktree / "README.md").write_text("Resolved change\n", encoding="utf-8")
        git(worktree, "add", "README.md")
        git(worktree, "-c", "core.editor=true", "rebase", "--continue")
        git(worktree, "push", "-q", "origin", "HEAD")
        git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        self.assertTrue((worktree / ".git").is_file())
        self.assertTrue((git_dir / "REBASE_HEAD").is_file())
        self.assertFalse((git_dir / "rebase-merge").exists())
        self.assertFalse((git_dir / "rebase-apply").exists())
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        self.assertTrue((git_dir / "REBASE_HEAD").is_file())

    def test_clean_in_progress_rebase_still_blocks_archiving(self):
        _, item, worktree = self.ended_writer()
        (worktree / "README.md").write_text("Topic change\n", encoding="utf-8")
        git(worktree, "commit", "-qam", "Topic change")
        git(worktree, "push", "-q", "origin", "HEAD")
        with self.assertRaises(subprocess.CalledProcessError) as paused:
            git(worktree, "-c", "core.editor=true", "rebase", "-i",
                "--exec", "false", "HEAD~1")
        self.assertEqual(paused.exception.returncode, 1)
        git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        self.assertTrue((git_dir / "rebase-merge").is_dir())
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertFalse(self.check_archive(item)["can_archive"])
        checked = shift_archive.archive_check(self.api, self.config, self.charter,
                                      "helper", "creator", worktree=worktree)
        self.assertFalse(checked["can_archive"])
        self.assertIn("in-progress Git operation", checked["reason"])
        self.assertTrue((git_dir / "rebase-merge").is_dir())

    def test_explicit_worktree_needs_a_registered_origin(self):
        _, _, worktree = self.ended_writer()
        git(worktree, "remote", "set-url", "origin", (worktree / "elsewhere").as_uri())
        with mock.patch.object(shift_archive, "_archive_preservation") as preservation:
            checked = shift_archive.archive_check(self.api, self.config, self.charter,
                                                  "helper", "creator", worktree=worktree)
        self.assertFalse(checked["can_archive"])
        self.assertIn("not a registered repository", checked["reason"])
        preservation.assert_not_called()

    def test_other_operation_markers_still_block_clean_worktree(self):
        _, item, worktree = self.ended_writer()
        git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                     "rebase-apply", "sequencer", "BISECT_START"):
            with self.subTest(marker=name):
                marker = git_dir / name
                directory = name in ("rebase-apply", "sequencer")
                if directory:
                    marker.mkdir()
                else:
                    marker.write_text(git(worktree, "rev-parse", "HEAD") + "\n", encoding="utf-8")
                try:
                    self.assertEqual(git(worktree, "status", "--porcelain"), "")
                    checked = self.check_archive(item)
                    self.assertFalse(checked["can_archive"])
                    self.assertIn("in-progress Git operation", checked["reason"])
                    self.assertTrue(marker.exists())
                finally:
                    if directory:
                        marker.rmdir()
                    else:
                        marker.unlink()

    def test_local_changes_and_unpushed_commits_block_archiving(self):
        _, item, worktree = self.ended_writer()
        readme = worktree / "README.md"
        readme.write_text("changed\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("local changes", checked["reason"])
        git(worktree, "add", "README.md")
        git(worktree, "commit", "-q", "-m", "Unpushed work")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("not pushed", checked["reason"])
        flags = self.api("/v1/flags")["flags"]
        self.assertTrue(any(flag["kind"] == "orphan_session" and "not pushed" in flag["reason"]
                            for flag in flags))
        git(worktree, "push", "-q", "origin", "HEAD")
        self.assertTrue(self.check_archive(item)["can_archive"])
        (worktree / "notes.txt").write_text("preserve me\n", encoding="utf-8")
        self.assertFalse(self.check_archive(item)["can_archive"])
        self.assertEqual((worktree / "notes.txt").read_text(encoding="utf-8"), "preserve me\n")

    def test_read_only_archive_keeps_local_guards_and_can_use_live_tip_without_tracking_ref(self):
        _, item, worktree = self.ended_writer()
        branch = git(worktree, "branch", "--show-current")
        tracking = f"refs/remotes/origin/{branch}"
        git(worktree, "update-ref", "-d", tracking)
        git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
        index = (git_dir / "index").read_bytes()
        with mock.patch.object(workspaces, "_git_lock", side_effect=AssertionError("read-only Git lock")):
            checked = self.check_archive(item, read_only=True)
            self.assertTrue(checked["can_archive"], checked)
            self.assertEqual(git(worktree, "for-each-ref", "--format=%(refname)", tracking), "")
            self.assertEqual((git_dir / "index").read_bytes(), index)

            git(worktree, "update-index", "--assume-unchanged", "README.md")
            self.assertIn("Index entries can hide local changes",
                          self.check_archive(item, read_only=True)["reason"])
            git(worktree, "update-index", "--no-assume-unchanged", "README.md")
            (git_dir / "CHERRY_PICK_HEAD").write_text(git(worktree, "rev-parse", "HEAD") + "\n")
            self.assertIn("in-progress Git operation", self.check_archive(item, read_only=True)["reason"])
            (git_dir / "CHERRY_PICK_HEAD").unlink()

            (worktree / "README.md").write_text("changed\n", encoding="utf-8")
            checked = self.check_archive(item, read_only=True)
            self.assertFalse(checked["can_archive"], checked)
            self.assertIn("local changes", checked["reason"])
            git(worktree, "commit", "-qam", "Local work")
            checked = self.check_archive(item, read_only=True)
            self.assertFalse(checked["can_archive"], checked)
            self.assertIn("not pushed", checked["reason"])
            self.assertEqual(self.api("/v1/session-archives?session_id=worker")["record"]["outcome"], "blocked")
            grafts = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts"))
            head = git(worktree, "rev-parse", "HEAD")
            grafts.write_text(f"{git(worktree, 'rev-parse', 'HEAD~1')} {head}\n{head}\n", encoding="ascii")
            checked = self.check_archive(item, read_only=True)
            self.assertFalse(checked["can_archive"], checked)
            self.assertIn("grafts", checked["reason"])

    def test_read_only_archive_blocks_when_live_origin_tip_is_missing_locally(self):
        _, item, worktree = self.ended_writer(push=False)
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        # The test checkout normally sees newly pushed objects through its origin alternate.
        git(checkout, "repack", "-a")
        alternates = git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects/info/alternates")
        Path(alternates).unlink()
        other = checkout.parent / "other"
        git(checkout.parent, "clone", "-q", "-b", "main", git(checkout, "remote", "get-url", "origin"),
            str(other))
        git(other, "commit", "--allow-empty", "-qm", "Remote-only tip")
        tip = git(other, "rev-parse", "HEAD")
        git(other, "push", "-q", "origin", "main")
        self.assertNotEqual(workspaces.run_git(worktree, "--no-lazy-fetch", "cat-file", "-e", tip,
                                              check=False).returncode, 0)
        tracking = "refs/remotes/origin/main"
        old = git(worktree, "rev-parse", tracking)
        checked = self.check_archive(item, read_only=True)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("without fetching", checked["reason"])
        self.assertIn(tip, checked["reason"])
        self.assertEqual(git(worktree, "rev-parse", tracking), old)

    def test_report_only_clean_worktree_without_remote_branch_can_archive(self):
        _, item, worktree = self.ended_writer(push=False)
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        (worktree / "report-notes.md").write_text("Keep these notes\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("local changes", checked["reason"])

    def test_never_pushed_local_commit_blocks_then_fresh_base_allows_retry(self):
        _, item, worktree = self.ended_writer(push=False)
        (worktree / "README.md").write_text("Unpublished work\n", encoding="utf-8")
        git(worktree, "commit", "-qam", "Local work")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("not pushed to origin/main", checked["reason"])
        self.assertEqual(self.api("/v1/session-archives?session_id=worker")["record"]["outcome"], "blocked")
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        stale_base = shift_archive.git(worktree, "rev-parse", "refs/remotes/origin/main").strip()
        git(checkout, "push", "-q", "origin", f"{shift_archive.git(worktree, 'rev-parse', 'HEAD').strip()}:main")
        git(worktree, "update-ref", "refs/remotes/origin/main", stale_base)
        self.assertTrue(shift_archive.git(worktree, "rev-list", "HEAD", "--not", "refs/remotes/origin/main").strip())
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        shift_archive.archive_result(self.api, "worker", "archived", "Creator archived after retry", "creator")
        self.assertEqual(self.api("/v1/session-archives?session_id=worker")["record"]["outcome"], "archived")

    def test_missing_topic_uses_item_target_branch_not_mapping_default(self):
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        git(checkout, "checkout", "-qb", "release")
        (checkout / "README.md").write_text("Release-only work\n", encoding="utf-8")
        git(checkout, "commit", "-qam", "Release base")
        git(checkout, "push", "-q", "origin", "release")
        _, item, _ = self.ended_writer(push=False, target_branch="release")
        checked = self.check_archive(item)
        self.assertTrue(checked["can_archive"], checked)
        git(checkout, "push", "-q", "origin", "--delete", "release")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("fetch", checked["reason"])

    def test_missing_remote_branch_cannot_use_stale_tracking_ref(self):
        _, item, worktree = self.ended_writer()
        (worktree / "README.md").write_text("Only on the deleted topic\n", encoding="utf-8")
        git(worktree, "commit", "-qam", "Published topic work")
        git(worktree, "push", "-q", "origin", "HEAD")
        branch = git(worktree, "branch", "--show-current")
        git(Path(self.config["repositories"]["repo"]["checkout"]), "push", "-q", "origin", "--delete", branch)
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertIn("not pushed to origin/main", checked["reason"])

    def test_archive_remote_lookup_and_fetch_failures_block(self):
        _, item, _ = self.ended_writer(push=False)
        original_git = shift_archive.git
        for operation in ("ls-remote", "fetch"):
            with self.subTest(operation=operation):
                def failing_git(path, *args):
                    if args[0] == operation:
                        raise shift_archive.WorkspaceError(f"Git {operation} failed: temporary network failure")
                    return original_git(path, *args)

                with mock.patch.object(shift_archive, "git", side_effect=failing_git):
                    checked = self.check_archive(item)
                self.assertFalse(checked["can_archive"])
                self.assertIn(f"Git {operation} failed: temporary network failure", checked["reason"])
        self.assertTrue(self.check_archive(item)["can_archive"])

    def test_refused_archive_persists_reason_and_flag_without_retry(self):
        captain, item, _ = self.ended_writer()
        self.assertTrue(self.check_archive(item)["can_archive"])
        shift_archive.archive_result(self.api, "worker", "refused", "Only the creator may archive", "creator")
        shift.heartbeat(self.api, self.charter, captain, state="ended", sessions=[])
        with mock.patch.object(shift_archive, "git", side_effect=AssertionError("Must not retry")):
            checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertEqual((checked["outcome"], checked["reason"]),
                         ("refused", "Only the creator may archive"))

        def orphans():
            return [flag for flag in self.api("/v1/flags")["flags"] if flag["kind"] == "orphan_session"]

        (flag,) = orphans()
        self.assertIn("Only the creator may archive", flag["reason"])
        self.assertFalse(flag["notify_owner"], "A session left open stays with Captains")
        recorded = shift_archive.archive_result(self.api, "worker", "blocked", "Do not replace refusal", "other")
        self.assertEqual(recorded["outcome"], "refused")
        shift_archive.archive_result(self.api, "worker", "archived", "Owner confirmed archived", "owner")
        self.assertEqual(orphans(), [])

    def test_archived_cleanup_notice_does_not_repeat_archive_check(self):
        _, item, _ = self.ended_writer()
        self.assertTrue(self.check_archive(item)["can_archive"])
        shift_archive.archive_result(self.api, "worker", "blocked", "Old writer check failed", "creator")
        with mock.patch.object(shift_archive, "_archive_preservation",
                               side_effect=AssertionError("Archived sessions must not be rechecked")):
            reconciled = shift_archive.archive_check(
                self.api, self.config, self.charter, "worker", "creator", native_archived="Exact native archive")
            checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertEqual(reconciled, checked)
        self.assertEqual(checked["outcome"], "archived")
        self.assertFalse(any(flag["kind"] == "orphan_session" and flag.get("session_id") == "worker"
                             for flag in self.api("/v1/flags")["flags"]))

    def test_keeper_archives_its_previous_captain_only_after_clean_handoff(self):
        captain = shift.start(self.api, self.charter, "previous-captain")["captain"]["id"]

        def check():
            return shift_archive.archive_check(self.api, self.config, self.charter,
                                       "previous-captain", "keeper", no_worktree=True)

        self.assertFalse(check()["can_archive"])
        with self.assertRaisesRegex(ValueError, "HTTP 409"):
            shift_archive.archive_result(self.api, "previous-captain", "archived", "Too early", "keeper")
        shift.handoff(self.api, self.charter, captain, "Clean handoff", "phx shift")
        shift.heartbeat(self.api, self.charter, captain, state="ended")
        self.assertFalse(check()["can_archive"])
        shift.start(self.api, self.charter, "successor", captain)
        self.assertTrue(check()["can_archive"])
        shift_archive.archive_result(self.api, "previous-captain", "archived",
                             "Archived previous Captain", "keeper")
        self.assertFalse(check()["can_archive"])

    def test_archive_check_cannot_bypass_writer_worktree_or_end_state(self):
        captain = shift.start(self.api, self.charter, "creator", config=self.config)["captain"]["id"]
        item = self.item()
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route, method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": "worker"})
        self.assertFalse(self.check_archive(item["id"])["can_archive"])
        with self.assertRaisesRegex(ValueError, "HTTP 409"):
            shift_archive.archive_result(self.api, "worker", "archived", "Still active", "creator")
        self.api(route + "/withdraw", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"],
            "reason": "Abandoned and stopped", "stopped": True})
        checked = shift_archive.archive_check(self.api, self.config, self.charter,
                                      "worker", "creator", no_worktree=True)
        self.assertFalse(checked["can_archive"])
        self.assertIn("registered writer", checked["reason"])
        shift.launch(self.api, self.config, self.charter, captain, item["id"])
        self.assertFalse(self.check_archive(item["id"])["can_archive"])

    def test_reported_alias_protects_a_live_captain_from_archival(self):
        app_id = "6a84f054-0000-4000-8000-000000000001"
        captain = shift.start(self.api, self.charter, f"ghapp://sessions/{app_id}")["captain"]["id"]
        shift.heartbeat(self.api, self.charter, captain, sessions=[
            {"id": "native-captain", "name": "Captain chat", "aliases": [app_id.upper(), "shared"]},
            {"id": "unrelated", "name": "Another chat", "aliases": ["shared"]}])
        checked = shift_archive.archive_check(self.api, self.config, self.charter,
                                              "native-captain", "keeper", no_worktree=True)
        self.assertFalse(checked["can_archive"])
        self.assertTrue(self.api("/v1/session-archives?session_id=shared")["active"])
        self.assertFalse(self.api("/v1/session-archives?session_id=unrelated")["active"])
        with self.assertRaisesRegex(ValueError, "HTTP 409"):
            shift_archive.archive_result(self.api, "native-captain", "archived", "Looks orphaned", "keeper")


if __name__ == "__main__":
    unittest.main()
