from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fixtures import git
from phalanx import reclaim_fence, worktree_inventory
from phalanx.git import run_git
from phalanx.api_client import APIError
from phalanx.preview_budget import deadline, remaining, time_slice
from phalanx.worktree_inventory import (
    ScopeRejected, _RemovalError, _check_current, _reclaim_one, _root_check, _storage_bytes,
    exact_targets, inventory, reclaim, scheduled_preview,
)
from phalanx.workspaces import WorkspaceError, WorkspaceManager, _git_lock

fenced = unittest.skipUnless(reclaim_fence.SUPPORTED, reclaim_fence.MISSING_CAPABILITY)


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
        self.paths = {"item": self.workspace.path}
        self.config = {"worktrees": self.manager.root, "repositories": {
            "repo": {"checkout": self.checkout, "base_branch": "main"}}}
        self.charter = {"repositories": {"repo"}}
        self.remotes = {"repo": str(self.origin)}

    def execution(self, item, *, status="completed", ended=True):
        return {"id": f"execution-{item}", "item_id": item, "repository_id": "repo", "status": status,
                "writer": {"id": f"writer-{item}", "state": "ended" if ended else "busy",
                           "ended_at": "ended" if ended else None, "session_id": f"session-{item}"}}

    def prepared(self, item):
        path = self.manager.prepare_from_origin(item, branch="main").path
        self.paths[item] = path
        return path

    def api(self, *executions, current=None):
        def call(route):
            if route.startswith("/v1/operator/items/"):
                item = route.rsplit("/", 1)[1]
                return {"item": current(item) if current else next(
                    row for row in executions if row["item_id"] == item)}
            kind = parse_qs(urlsplit(route).query)["kind"][0]
            return {"items": [row for row in executions
                              if (row["status"] in {"completed", "failed", "cancelled"}) == (kind == "closed")],
                    "next_cursor": None}
        return call

    def reclaim(self, api, **args):
        if args.get("apply") and "targets" not in args:
            args["targets"] = {path: git(path, "rev-parse", "HEAD") for path in self.paths.values() if path.is_dir()}
        return reclaim(api, self.config, self.charter, self.remotes, **args)

    def test_scheduled_preview_bounds_inspection_and_advances_past_slow_registration(self):
        self.prepared("other")
        self.prepared("later")
        ordered = sorted(self.paths, key=self.paths.get)
        slow, fast, later = ordered
        api = self.api(*(self.execution(item) for item in ordered))
        checkpoints = []

        def inspect(*args, **kwargs):
            if args[1]["item"] == slow:
                # Exhaust just this candidate's slice, not the enclosing maintenance budget.
                deadline.set(float("-inf"))
                remaining(0)
            return _reclaim_one(*args, **kwargs)

        def preview(cursor):
            with time_slice(90), patch("phalanx.worktree_inventory._reclaim_one", side_effect=inspect) as detail, \
                    patch("phalanx.worktree_inventory._root_check", wraps=_root_check) as root_check:
                report = scheduled_preview(api, self.config, self.charter, self.remotes, limit=2,
                                           cursor=cursor, checkpoint=lambda *parts: checkpoints.append(parts))
            return (report, [call.args[1]["item"] for call in detail.call_args_list],
                    {call.args[0] for call in root_check.call_args_list})

        report, inspected, inspected_paths = preview(None)
        self.assertEqual(inspected, [slow, fast])
        self.assertEqual(inspected_paths, {self.paths[slow], self.paths[fast]})
        self.assertEqual(report["remaining_blockers"], {"Scheduled detailed inspection timed out": 1})
        self.assertEqual([row["item"] for row in report["selected"]], [fast])
        self.assertEqual(checkpoints[-1], ("repo", str(self.paths[fast])))
        self.assertIsNone(report["unmapped_entries"])
        report, inspected, inspected_paths = preview(checkpoints[-1])
        self.assertEqual(inspected, [later])
        self.assertEqual(inspected_paths, {self.paths[later]})
        self.assertEqual([row["item"] for row in report["selected"]], [later])
        self.assertEqual(report["reclaimed_count"], 0)
        self.assertTrue(all(path.is_dir() for path in self.paths.values()))

    def test_scheduled_preview_resumes_at_first_detailed_check_deferred_by_batch_deadline(self):
        self.prepared("other")
        self.prepared("later")
        ordered = sorted(self.paths, key=self.paths.get)
        api = self.api(*(self.execution(item) for item in ordered))
        checkpoints, inspected = [], []
        now = 0

        def inspect(*args, **kwargs):
            nonlocal now
            inspected.append(args[1]["item"])
            if inspected[-1] == ordered[0]:
                now += 90
            return 1

        def preview(cursor):
            with time_slice(90):
                return scheduled_preview(api, self.config, self.charter, self.remotes, limit=2,
                                         cursor=cursor, checkpoint=lambda *parts: checkpoints.append(parts))

        with patch("phalanx.preview_budget.monotonic", side_effect=lambda: now), \
                patch("phalanx.worktree_inventory._reclaim_one", side_effect=inspect):
            first = preview(None)
            self.assertEqual(inspected, ordered[:1])
            self.assertEqual(first["planned_count"], 0)
            self.assertEqual(checkpoints[-1], ("repo", str(self.paths[ordered[0]])))
            second = preview(checkpoints[-1])

        self.assertEqual(inspected, ordered)
        self.assertEqual([row["item"] for row in second["selected"]], ordered[1:])

    def test_inventory_correlates_paged_writer_evidence_and_keeps_unmapped_paths(self):
        unknown = self.manager.root / "unknown"
        unknown.mkdir()
        (self.manager.root / ".phalanx-launch-observation.json").write_text("{}", encoding="utf-8")
        (self.manager.root / ".phalanx-stray").mkdir()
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
        self.assertEqual(report["unmapped_entries"], [str(self.manager.root / ".phalanx-stray"), str(unknown)])
        row, = report["worktrees"]
        self.assertEqual((row["item"], row["head"]), ("item", self.workspace.head))
        self.assertEqual(row["executions"][0]["session"], "session")
        self.assertFalse(row["executions"][0]["writer_active"])
        self.assertEqual(row["historical_writer_sessions"], "unknown")
        self.assertEqual(row["tracked_cleanliness"], "unknown")
        self.assertEqual(row["preservation"], "head_reachable_from_current_origin")
        self.assertGreaterEqual(row["logical_bytes"], len(b"original\n"))
        self.assertEqual(row["reclamation_blockers"], [])
        with patch("phalanx.worktree_inventory.INSPECTION_SECONDS", 0):
            uninspected, = inventory(api, config, self.charter, self.remotes)["worktrees"]
            self.assertIsNone(uninspected["logical_bytes"])
            self.assertEqual(uninspected["reclamation_blockers"], ["Worktree inspection time budget exhausted"])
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

    def test_inventory_accepts_ordinary_git_and_writer_metadata_and_ignores_build_output(self):
        path = self.workspace.path
        git(path, "commit", "--allow-empty", "-m", "Finished change")
        git(path, "push", "origin", "HEAD:refs/heads/main")
        git(path, "fetch", "origin", "main")
        admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
        for name in ("phalanx-writer.json", "phalanx-writer-retired.json", "phalanx-writer.lock", "phalanx-kickoff.md",
                     "phalanx-writer-kickoff.md"):
            (admin / name).write_bytes(b"synthetic metadata")
        ignored = path / "ignored"
        ignored.mkdir()
        (ignored / "bundle.js").write_bytes(b"x" * 1024)
        api = self.api(self.execution("item"))
        row, = inventory(api, self.config, self.charter, self.remotes)["worktrees"]
        self.assertEqual(row["reclamation_blockers"], [])
        self.assertEqual(row["preservation"], "head_reachable_from_current_origin")
        self.assertGreaterEqual(row["logical_bytes"], 1024)
        (admin / "MERGE_HEAD").write_text(row["head"])
        blocked, = inventory(api, self.config, self.charter, self.remotes)["worktrees"]
        self.assertIn("Unclassified or inaccessible worktree Git metadata", blocked["reclamation_blockers"])

    @fenced
    def test_reclaim_preview_and_apply_honor_the_batch_limit_and_keep_shared_refs(self):
        second = self.prepared("second")
        api = self.api(self.execution("item"), self.execution("second"))
        with patch("phalanx.worktree_inventory._git_lock", side_effect=AssertionError("dry run writes a lock")):
            preview = self.reclaim(api, limit=1)
        self.assertEqual((preview["planned_count"], preview["reclaimed_count"]), (1, 0))
        self.assertEqual(preview["remaining_blockers"], {"Deferred by batch limit": 1})
        self.assertTrue(self.workspace.path.is_dir() and second.is_dir())
        before = git(self.checkout, "show-ref")
        planned, = preview["selected"]
        applied = self.reclaim(api, limit=1, apply=True, targets={Path(planned["path"]): planned["head"]})
        self.assertEqual((applied["planned_count"], applied["reclaimed_count"]), (0, 1))
        self.assertEqual(applied["reclaimed_bytes"], preview["planned_bytes"])
        self.assertGreater(applied["reclaimed_bytes"], 0)
        self.assertEqual(applied["selected"], preview["selected"])
        self.assertFalse(Path(applied["selected"][0]["path"]).exists())
        self.assertEqual([path.name for path in self.manager.root.iterdir() if path.name.startswith(".")], [])
        self.assertTrue(Path(applied["remaining_worktrees"][0]["path"]).is_dir())
        self.assertEqual(applied["prune"], {"repo": "Prune preview found no stale Git registrations"})
        self.assertEqual(git(self.checkout, "show-ref"), before)

    def test_apply_requires_exact_head_and_keeps_unclassified_ignored_data(self):
        path = self.workspace.path
        api = self.api(self.execution("item"))
        with self.assertRaisesRegex(WorkspaceError, "exact worktree path and HEAD"):
            self.reclaim(api, apply=True, targets=None)
        wrong = self.reclaim(api, apply=True, targets={path: "1" * 40})
        self.assertEqual(wrong["reclaimed_count"], 0)
        self.assertIn("Not an exact target authorized", next(iter(wrong["remaining_blockers"])))
        (path / "ignored").mkdir()
        local = path / "ignored" / "draft.txt"
        local.write_bytes(b"unsaved work\n")
        blocked = self.reclaim(api, apply=True)
        self.assertEqual(blocked["remaining_blockers"],
                         {"Worktree contains unclassified local files, including ignored files": 1})
        self.assertEqual(local.read_bytes(), b"unsaved work\n")

    def test_exact_targets_refuse_broad_unresolved_or_ambiguous_paths(self):
        root = self.manager.root.resolve()
        path, head = self.workspace.path, self.workspace.head
        (root / ".item.reclaiming").mkdir()
        nested = path / "nested"
        nested.mkdir()
        refused = {
            "relative": [(path.name, head)], "wildcard": [(str(root / "it*"), head)],
            "glob class": [(str(root / "[i]tem"), head)], "root": [(str(root), head)],
            "above root": [(str(root.parent), head)], "nested": [(str(nested), head)],
            "quarantine": [(str(root / ".item.reclaiming"), head)], "missing": [(str(root / "gone"), head)],
            "dot segment": [(f"{root}{os.sep}.{os.sep}{path.name}", head)],
            "parent segment": [(str(root / "x" / ".." / path.name), head)],
            "trailing separator": [(str(path) + os.sep, head)], "padded": [(f" {path}", head)],
            "abbreviated head": [(str(path), head[:12])], "duplicate": [(str(path), head)] * 2,
            "empty": [], "too many": [(str(path), head)] * 11,
        }
        for case, pairs in refused.items():
            with self.subTest(case), self.assertRaises(ScopeRejected):
                exact_targets(self.config, pairs)
        with self.assertRaisesRegex(ScopeRejected, "filesystem root"):
            exact_targets({"worktrees": Path(root.anchor)}, [(str(path), head)])
        self.assertEqual(exact_targets(self.config, [(str(path), head)]), {path: head})
        self.assertTrue(path.is_dir() and nested.is_dir())

    def test_redirected_target_is_refused_without_following_it(self):
        aside = self.manager.root.parent / "aside"
        aside.mkdir()
        (aside / "keep").write_bytes(b"external data\n")
        link = self.manager.root / "link"
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(aside), str(link))
            else:
                link.symlink_to(aside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Cannot create a directory redirect: {exc}")
        with self.assertRaisesRegex(ScopeRejected, "redirected"):
            exact_targets(self.config, [(str(link), self.workspace.head)])
        self.assertEqual((aside / "keep").read_bytes(), b"external data\n")

    def test_unregistered_target_rejects_the_whole_operation_before_removal(self):
        stray = self.manager.root / "stray"
        stray.mkdir()
        with self.assertRaisesRegex(ScopeRejected, "not registered"):
            self.reclaim(self.api(self.execution("item")), apply=True,
                         targets={self.workspace.path: self.workspace.head, stray: self.workspace.head})
        self.assertTrue(self.workspace.path.is_dir() and stray.is_dir())
        with self.assertRaisesRegex(ScopeRejected, "only accepted for an explicit apply"):
            self.reclaim(self.api(self.execution("item")), targets={self.workspace.path: self.workspace.head})

    @fenced
    def test_target_redirected_after_scope_check_is_left_in_place(self):
        path = self.workspace.path
        aside = self.manager.root.parent / "moved-away"
        real_scan = worktree_inventory._scan

        def scan_then_swap(*args, **kwargs):
            result = real_scan(*args, **kwargs)
            path.rename(aside)
            import _winapi
            _winapi.CreateJunction(str(aside), str(path))
            return result

        with patch("phalanx.worktree_inventory._scan", scan_then_swap):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertIn("redirected", next(iter(result["remaining_blockers"])))
        self.assertEqual(result["uncertain_removals"], {})
        self.assertEqual((aside / "source").read_bytes(), b"original\n")

    def test_reclaim_protects_active_dirty_untracked_and_unpushed_work(self):
        active = self.prepared("active")
        untracked = self.prepared("untracked")
        unpushed = self.prepared("unpushed")
        dirty = self.workspace.path
        (dirty / "source").write_bytes(b"valuable modifications\n")
        (untracked / "notes").write_bytes(b"keep these notes\n")
        git(unpushed, "commit", "--allow-empty", "-m", "Unpublished commit")
        api = self.api(self.execution("item"), self.execution("active", status="running", ended=False),
                       self.execution("untracked"), self.execution("unpushed"))
        result = self.reclaim(api, apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"], {
            "Execution is not completed or writer/session evidence is incomplete": 1,
            "Worktree has tracked changes or non-ignored untracked data": 1,
            "Git reports non-ignored untracked data": 1,
            "HEAD preservation could not be proven without updating refs": 1,
        })
        self.assertTrue(all(path.is_dir() for path in (active, dirty, untracked, unpushed)))
        git(unpushed, "reset", "--keep", self.workspace.head)
        reset = self.reclaim(api, apply=True)
        self.assertIn("Worktree HEAD or reflog contains commits not verified on current origin",
                      reset["remaining_blockers"])
        self.assertTrue(unpushed.is_dir())

    def test_reclaim_rechecks_current_binding_before_any_removal(self):
        for stale in ("rerun", "unavailable"):
            def current(item):
                if stale == "unavailable":
                    raise APIError("Unavailable", 503)
                return self.execution(item, status="queued", ended=False) | {"id": "new-execution"}
            with self.subTest(stale=stale):
                result = self.reclaim(self.api(self.execution("item"), current=current), apply=True)
                self.assertEqual(result["reclaimed_count"], 0)
                self.assertEqual(result["remaining_blockers"],
                                 {"Current completed execution and ended writer could not be reverified": 1})
                self.assertTrue(self.workspace.path.is_dir())

    def test_apply_refreshes_registrations_after_acquiring_the_workspace_lock(self):
        path = self.workspace.path

        @contextmanager
        def after_inventory(common):
            git(self.checkout, "worktree", "lock", str(path))
            with _git_lock(common):
                yield

        with patch("phalanx.worktree_inventory._git_lock", after_inventory):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"],
                         {"Worktree registration, reservation or HEAD changed": 1})
        self.assertTrue(path.is_dir())

    def test_reclaim_protects_nested_git_metadata_even_when_ignored(self):
        nested = self.workspace.path / "ignored" / "nested" / ".GIT"
        nested.mkdir(parents=True)
        git(nested, "init", "--bare", "--initial-branch=main")
        result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"],
                         {"Worktree contains a nested checkout, mount, or unsupported file": 1})
        self.assertTrue((nested / "HEAD").is_file())

    def test_reclaim_preserves_unpublished_content_in_an_ignored_bare_repository(self):
        nested = self.workspace.path / "ignored" / "mirror.git"
        nested.mkdir(parents=True)
        git(nested, "init", "--bare", "--initial-branch=main")
        git(self.checkout, "push", str(nested), "main")
        oid = git(nested, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "-c", "commit.gpgSign=false", "commit-tree", "HEAD^{tree}", "-m", "Unpublished bare commit")
        git(nested, "update-ref", "refs/heads/main", oid)
        result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"], {"Worktree contains a nested Git repository": 1})
        self.assertEqual(git(nested, "rev-parse", "HEAD"), oid)

    def test_apply_rechecks_origin_after_scanning_candidate_storage(self):
        path = self.workspace.path
        branch = f"refs/heads/{self.workspace.branch}"
        git(path, "commit", "--allow-empty", "-m", "Temporarily published commit")
        git(path, "push", "origin", f"HEAD:{branch}")
        git(path, "reset", "--keep", self.workspace.head)

        def after_snapshot(path, deadline, *, removing=False):
            if removing:
                git(self.origin, "update-ref", "-d", branch)
            return _storage_bytes(path, deadline, removing=removing)

        with patch("phalanx.worktree_inventory._storage_bytes", after_snapshot):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"],
                         {"Worktree HEAD or reflog contains commits not verified on current origin": 1})
        self.assertTrue(path.is_dir())

    def test_apply_stops_checking_repository_candidates_when_origin_becomes_unavailable(self):
        other = self.prepared("other")
        api = self.api(self.execution("item"), self.execution("other"))
        with patch("phalanx.worktree_inventory._remote_heads", side_effect=[
                {"refs/heads/main": self.workspace.head}, WorkspaceError("Origin timed out")]):
            result = self.reclaim(api, apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"], {"Current origin heads could not be reverified": 2})
        self.assertTrue(self.workspace.path.is_dir() and other.is_dir())

    def test_apply_stops_after_uncertain_removal(self):
        other = self.prepared("other")
        api = self.api(self.execution("item"), self.execution("other"))
        with patch("phalanx.worktree_inventory._reclaim_one",
                   side_effect=_RemovalError("Removal could not be verified")) as remove:
            result = self.reclaim(api, apply=True)
        remove.assert_called_once()
        attempted = remove.call_args.args[1]
        self.assertEqual(result["uncertain_removals"], {attempted["item"]: attempted["head"]})
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertTrue(self.workspace.path.is_dir() and other.is_dir())

    def test_reclaim_retains_a_local_report_even_when_an_output_was_stored(self):
        admin = Path(git(self.workspace.path, "rev-parse", "--absolute-git-dir"))
        draft = admin / "phalanx-report.md"
        draft.write_bytes(b"Local report changes\n")
        result = self.reclaim(self.api(self.execution("item") | {
            "target": "report", "outcome": "report_stored"}), apply=True)
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"],
                         {"Unclassified or inaccessible worktree Git metadata": 1})
        self.assertEqual(draft.read_bytes(), b"Local report changes\n")

    @fenced
    def test_reclaim_does_not_prune_unrelated_metadata_or_run_external_filters(self):
        other = self.prepared("other")
        other_admin = Path(git(other, "rev-parse", "--absolute-git-dir"))
        common = self.manager.verify_checkout()
        (common / "info" / "attributes").write_bytes(b"source filter=tripwire\n")
        git(self.checkout, "config", "filter.tripwire.required", "true")
        git(self.checkout, "config", "filter.tripwire.clean", "nonexistent-phalanx-test-filter")

        def after_preview(path, *args, **kwargs):
            result = run_git(path, *args, **kwargs)
            if "prune" in args and "--dry-run" in args:
                (other_admin / "gitdir").unlink()
            return result

        with patch("phalanx.worktree_inventory.run_git", after_preview):
            result = self.reclaim(self.api(self.execution("item")), apply=True,
                                  targets={self.workspace.path: self.workspace.head})
        self.assertEqual(result["reclaimed_count"], 1)
        self.assertEqual(result["prune"], {"repo": "Prune preview found no stale Git registrations"})
        self.assertTrue(other.is_dir() and (other_admin / "HEAD").is_file())

    def assert_preserved_in_place(self, result, reason):
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual(result["remaining_blockers"], {reason: 1})
        self.assertEqual(result["uncertain_removals"], {})
        self.assertEqual(git(self.workspace.path, "rev-parse", "HEAD"), self.workspace.head)
        self.assertEqual([path.name for path in self.manager.root.iterdir() if path.name.startswith(".")], [])

    def fence_hook(self, before):
        real = reclaim_fence.hold

        @contextmanager
        def hold(root):
            with ExitStack() as stack:
                if Path(root).name.endswith(".reclaiming"):
                    before(Path(root), stack)
                with real(root) as tree:
                    yield tree
        return patch("phalanx.worktree_inventory.fence.hold", hold)

    def test_apply_fails_closed_without_a_mandatory_exclusion_fence(self):
        with patch("phalanx.worktree_inventory.fence.SUPPORTED", False):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assert_preserved_in_place(result, reclaim_fence.MISSING_CAPABILITY)

    @fenced
    def test_apply_leaves_a_checkout_in_use_at_its_exact_path(self):
        with (self.workspace.path / "source").open("rb"):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assert_preserved_in_place(result, "Worktree is in use or could not be fenced; left in place")

    @fenced
    def test_client_opening_the_quarantine_before_it_is_held_restores_the_exact_path(self):
        def client(root, stack):
            stack.enter_context((root / "source").open("rb"))

        with self.fence_hook(client):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assert_preserved_in_place(result, "Fenced worktree is in use by another process")

    @fenced
    def test_metadata_only_external_handle_stops_deletion_of_that_entry(self):
        source = self.workspace.path / "source"
        content = source.read_bytes()
        quarantine = self.workspace.path.with_name(f".{self.workspace.path.name}.reclaiming")
        script = ("import ctypes,sys,time;k=ctypes.WinDLL('kernel32');k.CreateFileW.restype=ctypes.c_void_p;"
                  "h=k.CreateFileW(sys.argv[1],0x100010,7,None,3,0,None);print(h not in (None,2**64-1),flush=True);"
                  "time.sleep(600)")

        def client(root, stack):
            # FILE_WRITE_EA and SYNCHRONIZE bypass share modes, so the exclusive hold still succeeds.
            process = subprocess.Popen([sys.executable, "-c", script, "\\\\?\\" + str(root / "source")],
                                       stdout=subprocess.PIPE, text=True)
            stack.callback(process.stdout.close)
            stack.callback(process.wait)
            stack.callback(process.kill)
            self.assertEqual(process.stdout.readline().strip(), "True")

        with self.fence_hook(client):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assertEqual(list(result["uncertain_removals"]), ["item"], result)
        self.assertEqual((quarantine / "source").read_bytes(), content)

    @fenced
    def test_fenced_verification_rechecks_files_added_after_the_prechecks(self):
        def late(root, stack):
            (root / "ignored").mkdir()
            (root / "ignored" / "late.txt").write_bytes(b"written during reclamation\n")

        def empty(root, stack):
            (root / "empty").mkdir()

        for hook, kept in ((late, Path("ignored", "late.txt")), (empty, Path("empty"))):
            with self.subTest(kept=kept), self.fence_hook(hook):
                result = self.reclaim(self.api(self.execution("item")), apply=True)
                self.assert_preserved_in_place(
                    result, "Fenced worktree has files outside the Git index or is missing indexed files")
                self.assertTrue((self.workspace.path / kept).exists())
                if kept.suffix:
                    (self.workspace.path / kept).unlink()
                (self.workspace.path / kept.parts[0]).rmdir()

    @fenced
    def test_changes_staged_by_an_external_client_block_removal(self):
        def modified(root, stack):
            (root / "source").write_bytes(b"staged edit\n")
            git(root, "add", "source")

        def added(root, stack):
            (root / "staged.txt").write_bytes(b"staged file\n")
            git(root, "add", "staged.txt")

        for hook, name, content in ((modified, "source", b"staged edit\n"), (added, "staged.txt", b"staged file\n")):
            with self.subTest(name=name), self.fence_hook(hook):
                result = self.reclaim(self.api(self.execution("item")), apply=True)
                self.assert_preserved_in_place(result, "Fenced worktree index differs from HEAD")
                self.assertEqual((self.workspace.path / name).read_bytes(), content)
                self.assertIn(name, git(self.workspace.path, "diff", "--cached", "--name-only"))
                git(self.workspace.path, "reset", "-q", "--hard")
                (self.workspace.path / "staged.txt").unlink(missing_ok=True)

    @fenced
    def test_entries_created_after_the_hold_are_preserved(self):
        real = _check_current

        def create(api, row, history):
            real(api, row, history)
            quarantine = self.workspace.path.with_name(f".{self.workspace.path.name}.reclaiming")
            if quarantine.exists():
                (quarantine / "new.txt").write_bytes(b"created while held\n")

        with patch("phalanx.worktree_inventory._check_current", create):
            result = self.reclaim(self.api(self.execution("item")), apply=True)
        self.assert_preserved_in_place(result, "An entry appeared in the fenced worktree after it was held")
        self.assertEqual((self.workspace.path / "new.txt").read_bytes(), b"created while held\n")

    @fenced
    def test_alternate_streams_block_removal_and_survive(self):
        for target in ("source", ""):
            with self.subTest(target=target or "root directory"):
                stream = f"{self.workspace.path / target if target else self.workspace.path}:note"
                with open(stream, "wb") as handle:
                    handle.write(b"stream data\n")
                result = self.reclaim(self.api(self.execution("item")), apply=True)
                self.assert_preserved_in_place(result, "Fenced entry has NTFS alternate data streams")
                with open(stream, "rb") as handle:
                    self.assertEqual(handle.read(), b"stream data\n")
                os.remove(stream)

    @fenced
    def test_restore_during_quarantine_keeps_both_copies_and_holds_further_removals(self):
        other = self.prepared("other")
        real = _check_current
        calls = []

        def restored(api, row, history):
            calls.append(row["item"])
            if len(calls) == 2:
                Path(row["path"]).mkdir()
                (Path(row["path"]) / "restored.txt").write_bytes(b"new client data\n")
                raise WorkspaceError("Current completed execution and ended writer could not be reverified")
            real(api, row, history)

        with patch("phalanx.worktree_inventory._check_current", restored):
            result = self.reclaim(self.api(self.execution("item"), self.execution("other")), apply=True)
        item = calls[0]
        path = self.paths[item]
        self.assertEqual(result["uncertain_removals"], {item: git(path.with_name(f".{path.name}.reclaiming"),
                                                                 "rev-parse", "HEAD")})
        self.assertEqual(result["reclaimed_count"], 0)
        self.assertEqual((path / "restored.txt").read_bytes(), b"new client data\n")
        self.assertTrue(other.is_dir() and self.workspace.path.is_dir())


class FenceTests(unittest.TestCase):
    def test_blob_match_accepts_only_the_exact_blob_or_its_crlf_checkout(self):
        oid = hashlib.sha1(b"blob 4\0a\nb\n").hexdigest()
        self.assertTrue(reclaim_fence.blob_matches(b"a\nb\n", oid, "sha1"))
        self.assertTrue(reclaim_fence.blob_matches(b"a\r\nb\r\n", oid, "sha1"))
        for changed in (b"a\r\nb\n", b"a\r\r\nb\r\n", b"a\nb\nc\n"):
            self.assertFalse(reclaim_fence.blob_matches(changed, oid, "sha1"))
