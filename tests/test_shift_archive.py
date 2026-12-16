from datetime import UTC, datetime
import hashlib
from pathlib import Path
from shutil import copytree
import subprocess
import unittest
from unittest import mock

from phalanx import shift, shift_archive, workspaces
from phalanx.api_client import APIClient
from phalanx.work_cli import credential

from fixtures import OWNER, SharedServerFixture, git, write_transaction
from shift_fixtures import ShiftRepositoryFixture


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
            manager.return_value.inspect.assert_called_once_with("item")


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

    def ended_writer(self, *, push=True, **options):
        captain = shift.start(self.api, self.charter, "creator", config=self.config)["captain"]["id"]
        item = self.item(**options)
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}/writer"
        self.api(route, method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": "worker"})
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

    def check_archive(self, item):
        return shift_archive.archive_check(self.api, self.config, self.charter, "worker", "creator", item_id=item)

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

    def completed_nondefault_writer(self, *, squash=False, later_integration=False):
        checkout = Path(self.config["repositories"]["repo"]["checkout"])
        remote = "https://github.com/example/archive.git"
        local = git(checkout, "remote", "get-url", "origin")
        git(checkout, "config", f"url.{local}.insteadOf", remote)
        git(checkout, "remote", "set-url", "origin", remote)
        self.assertEqual(self.request("/v1/repositories", OWNER, {"id": "github", "remote": remote})[0], 200)
        self.config["repositories"]["github"] = self.config["repositories"]["repo"]
        self.charter["repositories"].append("github")
        captain = shift.start(self.api, self.charter, "creator", config=self.config)["captain"]["id"]
        item = self.item(repository="github", target="checked_in", target_branch="main")
        launched = shift.launch(self.api, self.config, self.charter, captain, item["id"])
        route = f"/v1/items/{item['id']}/executions/{launched['execution_id']}"
        self.api(route + "/writer", method="PATCH", body={
            "captain_id": captain, "writer_id": launched["writer"]["id"], "session_id": "worker"})
        worktree = Path(launched["worktree"])
        branch = "topic/registered-delivery"
        git(worktree, "branch", "-m", branch)
        (worktree / "delivered.txt").write_text("Delivered change\n", encoding="utf-8")
        git(worktree, "add", "delivered.txt")
        git(worktree, "commit", "-qm", "Delivered change")
        head = git(worktree, "rev-parse", "HEAD")
        git(worktree, "push", "-q", "origin", "HEAD")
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
            git(worktree, "push", "-q", "origin", "HEAD")
        self.api(route + "/github-observation", body={
            "observed_at": datetime.now(UTC).isoformat(), "target_base": "main",
            "pr": {"number": 7, "state": "closed", "merged": True, "draft": False,
                   "head_ref": branch, "head_sha": head, "base_ref": "main", "base_sha": base,
                   "merge_commit": merge}})
        closed = self.api(f"/v1/items/{item['id']}")
        self.assertEqual(closed["execution"]["state"]["status"], "completed")
        return item["id"], worktree, head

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

    def test_completed_merge_tree_still_requires_pushed_history_and_exact_target_merge(self):
        item, worktree, _ = self.completed_nondefault_writer(later_integration=True)
        checkout = Path(self.config["repositories"]["github"]["checkout"])
        git(worktree, "commit", "--allow-empty", "-qm", "Unpushed identical tree")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("not pushed", checked["reason"])
        git(worktree, "push", "-q", "origin", "HEAD")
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
        git(worktree, "push", "-q", "origin", "HEAD")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("exact merge tree", checked["reason"])
        self.assertEqual((worktree / "unrelated.txt").read_text(), "Not part of this execution\n")

    def test_completed_archive_blocks_dirty_unpushed_and_different_pushed_heads(self):
        item, worktree, _ = self.completed_nondefault_writer()
        (worktree / "notes.txt").write_text("Keep local notes\n", encoding="utf-8")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("local changes", checked["reason"])
        git(worktree, "add", "notes.txt")
        git(worktree, "commit", "-qm", "Unpublished follow-up")
        self.assertFalse(self.check_archive(item)["can_archive"])
        git(worktree, "push", "-q", "origin", "HEAD")
        checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"], checked)
        self.assertIn("delivered head", checked["reason"])
        self.assertEqual((worktree / "notes.txt").read_text(encoding="utf-8"), "Keep local notes\n")

    def test_completed_archive_retains_remote_registration_and_backlink_guards(self):
        item, worktree, _ = self.completed_nondefault_writer()
        checkout = Path(self.config["repositories"]["github"]["checkout"])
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
        self.assertRegex(checked["reason"], "registered remote|single nonempty origin URL")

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
        status = shift.status(self.api, self.charter)
        self.assertEqual(status["items"], [])
        owned = next(entry for entry in status["captains"] if entry["id"] == captain)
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
        self.assertTrue(self.check_archive(item)["can_archive"])
        shift_archive.archive_result(self.api, "worker", "archived", "Native confirmation", "creator")
        self.assertEqual(shift_archive.archive_status(self.api, "worker")["record"]["outcome"], "archived")
        self.assertEqual(self.api(route)["ended_writers"], window)
        self.assertEqual(self.api(route)["cleanup_pending"], 100)
        self.assertTrue(worktree.is_dir())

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
        flags = self.api("/v1/flags")["flags"]
        self.assertTrue(any(flag["kind"] == "orphan_session"
                            and "Only the creator may archive" in flag["reason"] for flag in flags))
        recorded = shift_archive.archive_result(self.api, "worker", "blocked", "Do not replace refusal", "other")
        self.assertEqual(recorded["outcome"], "refused")
        shift_archive.archive_result(self.api, "worker", "archived", "Owner confirmed archived", "owner")
        self.assertFalse(any(flag["kind"] == "orphan_session" for flag in self.api("/v1/flags")["flags"]))

    def test_archived_cleanup_notice_does_not_repeat_archive_check(self):
        _, item, _ = self.ended_writer()
        self.assertTrue(self.check_archive(item)["can_archive"])
        shift_archive.archive_result(self.api, "worker", "archived", "Creator archived worker", "creator")
        with mock.patch.object(shift_archive, "_archive_preservation",
                               side_effect=AssertionError("Archived sessions must not be rechecked")):
            checked = self.check_archive(item)
        self.assertFalse(checked["can_archive"])
        self.assertEqual(checked["outcome"], "archived")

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
