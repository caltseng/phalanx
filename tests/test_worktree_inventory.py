from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from fixtures import git
from phalanx.git import run_git
from phalanx.worktree_inventory import inventory
from phalanx.workspaces import WorkspaceManager


class WorktreeInventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="phalanx inventory ")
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
        common = self.manager.verify_checkout()
        (common / "info" / "attributes").write_bytes(b"source filter=tripwire\n")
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
        self.assertEqual(row["reclamation_blockers"], [])
        (common / "info" / "grafts").write_text(f"{self.workspace.head}\n")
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
