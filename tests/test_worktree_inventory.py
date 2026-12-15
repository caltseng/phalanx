from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from fixtures import git
from phalanx.git import run_git
from phalanx.worktree_inventory import Retirement, inventory, reclaim
from phalanx.workspaces import WorkspaceError, WorkspaceManager, owner_ref


class WorktreeInventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="phalanx retirement ")
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name).resolve()
        self.checkout = folder / "primary"
        self.origin = folder / "origin"
        self.checkout.mkdir()
        self.origin.mkdir()
        git(self.origin, "init", "--bare", "--initial-branch=main")
        git(self.checkout, "init", "--initial-branch=main")
        git(self.checkout, "config", "user.name", "Test")
        git(self.checkout, "config", "user.email", "test@example.invalid")
        git(self.checkout, "config", "core.autocrlf", "false")
        git(self.checkout, "config", "commit.gpgSign", "false")
        git(self.checkout, "remote", "add", "origin", str(self.origin))
        (self.checkout / "source").write_bytes(b"original\n")
        (self.checkout / ".gitignore").write_bytes(b"ignored/\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-m", "base")
        git(self.checkout, "push", "origin", "main")
        self.manager = WorkspaceManager(self.checkout, str(self.origin), folder / "direct")
        self.workspace = self.manager.prepare_from_origin("item", branch="main")
        self.retirement = Retirement("item", "execution", "writer", "session", self.workspace.head,
                                     self.manager._verify_checkout(), self.workspace.path)

    @contextmanager
    def isolated_fixture(self, request):
        self.assertEqual(request, self.retirement)
        yield self.retirement

    def reclaim(self, **options):
        return reclaim(self.manager, self.retirement, self.isolated_fixture,
                       base_branch="main", **options)

    def test_removes_only_matching_clean_worktree_and_reconciles_without_replay(self):
        refs = git(self.checkout, "show-ref")
        self.assertEqual(self.reclaim(observe_only=True), "present")
        self.assertEqual(self.reclaim(), "removed")
        self.assertFalse(self.workspace.path.exists())
        self.assertEqual(self.reclaim(observe_only=True), "absent")
        self.assertEqual(git(self.checkout, "show-ref"), refs)
        self.assertTrue((self.checkout / "source").is_file())

    def test_refuses_missing_identity_or_a_rebound_session(self):
        for proof in (None, replace(self.retirement, session="different")):
            with self.subTest(proof=proof):
                @contextmanager
                def invalid_guard(_):
                    yield proof

                with self.assertRaisesRegex(WorkspaceError, "proof"):
                    reclaim(self.manager, self.retirement, invalid_guard, base_branch="main")
        git(self.checkout, "update-ref", "-d", owner_ref(self.workspace.path))
        with self.assertRaisesRegex(WorkspaceError, "reservation"):
            self.reclaim()
        self.assertTrue(self.workspace.path.exists())

    def test_refuses_guard_for_another_checkout_with_the_same_item_and_head(self):
        checkout = self.checkout.parent / "other-checkout"
        git(self.origin, "clone", str(self.origin), str(checkout))
        other_manager = WorkspaceManager(checkout, str(self.origin), self.manager.root)
        other = other_manager.prepare_from_origin("item", branch="main")
        self.assertEqual(other.head, self.workspace.head)
        with self.assertRaisesRegex(WorkspaceError, "different local checkout"):
            reclaim(other_manager, self.retirement, self.isolated_fixture, base_branch="main")
        self.assertTrue(self.workspace.path.exists())
        self.assertTrue(other.path.exists())

    def test_refuses_ignored_data_and_unclassified_metadata_without_reading_it(self):
        ignored = self.workspace.path / "ignored"
        ignored.mkdir()
        (ignored / "fixture").write_bytes(b"synthetic ignored data")
        with self.assertRaisesRegex(WorkspaceError, "ignored"):
            self.reclaim()
        (ignored / "fixture").unlink()
        ignored.rmdir()
        admin = Path(git(self.workspace.path, "rev-parse", "--absolute-git-dir"))
        marker = admin / "opaque-runtime-state"
        marker.write_bytes(b"synthetic")
        with self.assertRaisesRegex(WorkspaceError, "unclassified Git metadata"):
            self.reclaim()
        self.assertTrue(marker.exists())

    def test_refuses_write_during_guard_acquisition_and_interrupted_registration(self):
        @contextmanager
        def late_write(_request):
            (self.workspace.path / "untracked").write_bytes(b"new")
            yield self.retirement

        with self.assertRaisesRegex(WorkspaceError, "untracked"):
            reclaim(self.manager, self.retirement, late_write, base_branch="main")
        self.assertTrue((self.workspace.path / "untracked").exists())
        admin = Path(git(self.workspace.path, "rev-parse", "--absolute-git-dir"))
        (admin / "locked").write_bytes(b"interrupted fixture")
        with self.assertRaisesRegex(WorkspaceError, "unsafe or cleanup is incomplete"):
            self.reclaim(observe_only=True)

    def test_refuses_local_only_reflog_commit_even_if_head_is_preserved(self):
        git(self.workspace.path, "switch", "--detach")
        commit = git(self.workspace.path, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local only")
        git(self.workspace.path, "update-ref", "HEAD", commit)
        git(self.workspace.path, "switch", self.workspace.branch)
        with self.assertRaisesRegex(WorkspaceError, "reflog commits"):
            self.reclaim()

    def test_inventory_correlates_paged_writer_evidence_and_keeps_unmapped_paths(self):
        unknown = self.manager.root / "unknown"
        unknown.mkdir()
        execution = {
            "id": "execution", "item_id": "item", "repository_id": "repo", "status": "completed",
            "writer": {"id": "writer", "state": "ended", "ended_at": "ended", "session_id": "session"},
        }

        def api(route):
            query = parse_qs(urlsplit(route).query)
            self.assertEqual(query["repository"], ["repo"])
            if query["kind"] == ["open"]:
                return {"items": [], "next_cursor": None}
            if "cursor" not in query:
                return {"items": [], "next_cursor": "next"}
            self.assertEqual(query["cursor"], ["next"])
            return {"items": [execution], "next_cursor": None}

        config = {"worktrees": self.manager.root, "repositories": {
            "repo": {"checkout": self.checkout, "base_branch": "main"}}}
        (self.manager._verify_checkout() / "info" / "attributes").write_bytes(b"source filter=tripwire\n")
        git(self.checkout, "config", "filter.tripwire.required", "true")
        git(self.checkout, "config", "filter.tripwire.clean", "nonexistent-phalanx-test-filter")
        (self.workspace.path / "source").write_bytes(b"changed synthetic data\n")
        report = inventory(api, config, {"repositories": {"repo"}}, {"repo": str(self.origin)})
        self.assertEqual(report["errors"], {})
        self.assertEqual(report["unmapped_entries"], [str(unknown)])
        row, = report["worktrees"]
        self.assertEqual((row["item"], row["head"]), ("item", self.workspace.head))
        self.assertEqual(row["executions"][0]["session"], "session")
        self.assertFalse(row["executions"][0]["writer_active"])
        self.assertEqual(row["historical_writer_sessions"], "unknown")
        self.assertEqual(row["tracked_cleanliness"], "unknown")
        self.assertEqual(row["preservation"], "head_reachable_from_current_origin")
        self.assertGreaterEqual(row["logical_bytes"], len(b"original\n"))
        self.assertIn("No exclusive runtime and launch retirement guard", row["reclamation_blockers"])
        with self.assertRaisesRegex(WorkspaceError, "checkout filter"):
            self.reclaim()
        (self.manager._verify_checkout() / "info" / "grafts").write_text(f"{self.workspace.head}\n")
        grafted, = inventory(api, config, {"repositories": {"repo"}},
                             {"repo": str(self.origin)})["worktrees"]
        self.assertEqual(grafted["preservation"], "unknown")
        self.assertTrue(any("Git grafts" in reason for reason in grafted["reclamation_blockers"]))

    def test_inventory_does_not_lazy_fetch_a_missing_promisor_tip(self):
        checkout = self.checkout.parent / "remote-writer"
        git(self.origin, "clone", str(self.origin), str(checkout))
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "new remote tip")
        git(checkout, "push", "origin", "main")
        tip = git(checkout, "rev-parse", "HEAD")
        git(self.checkout, "config", "core.repositoryformatversion", "1")
        git(self.checkout, "config", "remote.origin.promisor", "true")
        git(self.checkout, "config", "extensions.partialClone", "origin")

        def api(route):
            row = {"repository_id": "repo", "item_id": "item", "id": "execution", "status": "completed"}
            return {"items": [row] if "kind=closed" in route else [], "next_cursor": None}

        config = {"worktrees": self.manager.root, "repositories": {
            "repo": {"checkout": self.checkout, "base_branch": "main"}}}
        report = inventory(api, config, {"repositories": {"repo"}}, {"repo": str(self.origin)})
        row, = report["worktrees"]
        self.assertEqual(row["item"], "item")
        self.assertEqual(row["preservation"], "unknown")
        self.assertNotEqual(run_git(self.checkout, "--no-lazy-fetch", "cat-file", "-e", tip,
                                    check=False).returncode, 0)
