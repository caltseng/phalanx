import concurrent.futures
import hashlib
import os
from pathlib import Path
from shutil import copytree
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from phalanx import workspaces
from phalanx.git import run_git
from phalanx.work_cli import post_result, refuse_base_candidate
from phalanx.workspaces import WorkspaceError, WorkspaceManager

from fixtures import git, global_git_config


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="phalanx test ")
        cls.addClassCleanup(temp.cleanup)
        directory = Path(temp.name).resolve()
        cls.seed = directory / "checkout"
        cls.seed.mkdir()
        git(cls.seed, "init", "--initial-branch=main")
        git(cls.seed, "config", "user.name", "Phalanx tests")
        git(cls.seed, "config", "user.email", "tests@example.invalid")
        git(cls.seed, "config", "core.hooksPath", str(directory / "no-hooks"))
        git(cls.seed, "config", "commit.gpgSign", "false")
        (cls.seed / "source").write_text("original\n")
        (cls.seed / ".gitignore").write_text("ignored/\n")
        git(cls.seed, "add", ".")
        git(cls.seed, "commit", "-m", "base")
        cls.base = git(cls.seed, "rev-parse", "HEAD")
        cls.origin = directory / "fixture-origin.git"
        git(directory, "init", "--bare", str(cls.origin))
        git(cls.seed, "remote", "add", "origin", str(cls.origin))
        git(cls.seed, "push", str(cls.origin), "main")
        git(cls.seed, "update-ref", "refs/remotes/origin/main", cls.base)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="phalanx test ")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.checkout = self.directory / "checkout"
        self.root = self.directory / "workspaces"
        copytree(self.seed, self.checkout)
        self.manager = WorkspaceManager(self.checkout, str(self.origin), self.root)

    def prepare(self, item="item", manager=None):
        manager = manager or self.manager
        return manager.prepare_from_origin(item, branch="main")

    def test_read_only_status_does_not_invoke_clean_filter(self):
        workspace = self.prepare()
        marker = (self.directory / "filter-invoked").as_posix()
        (workspace.path / ".gitattributes").write_text("source filter=probe\n", encoding="ascii")
        git(workspace.path, "add", ".gitattributes")
        git(workspace.path, "commit", "-qm", "Configure tracked attributes")
        git(workspace.path, "config", "filter.probe.clean", f'echo invoked > "{marker}"; cat')
        source = workspace.path / "source"
        old = source.stat()
        source.write_text("modified\n", encoding="ascii")
        os.utime(source, (old.st_atime, old.st_mtime + 2))
        with self.assertRaisesRegex(WorkspaceError, "clean filter 'probe' failed"):
            self.manager.inspect("item", read_only=True)
        self.assertFalse(Path(marker).exists())
        with self.assertRaisesRegex(WorkspaceError, "filter.probe.clean"):
            self.manager.inspect("item")
        self.assertFalse(Path(marker).exists())

    def test_read_only_status_rejects_gitlinks_added_or_removed_in_index(self):
        workspace = self.prepare()
        git(workspace.path, "update-index", "--add", "--cacheinfo", f"160000,{self.base},nested")
        with self.assertRaisesRegex(WorkspaceError, "cannot verify submodules"):
            self.manager.inspect("item", read_only=True)
        git(workspace.path, "commit", "-qm", "Record gitlink")
        git(workspace.path, "update-index", "--force-remove", "nested")
        with self.assertRaisesRegex(WorkspaceError, "cannot verify submodules"):
            self.manager.inspect("item", read_only=True)

    def test_read_only_status_rejects_filter_name_with_config_separator(self):
        workspace = self.prepare()
        git(workspace.path, "config", "filter.asset=v2.clean", "cat")
        with self.assertRaisesRegex(WorkspaceError, "cannot disable a Git filter"):
            workspaces.read_only_status(workspace.path)

    def test_read_only_status_requires_worktree_root(self):
        workspace = self.prepare()
        nested = workspace.path / "nested"
        nested.mkdir()
        with self.assertRaisesRegex(WorkspaceError, "requires the worktree root"):
            workspaces.read_only_status(nested)

    def test_isolation_and_dirty_recovery_at_current_head(self):
        first = self.prepare("../item:α")
        second = self.prepare("item:α")
        self.assertEqual(first.head, self.base)
        self.assertFalse(first.dirty)
        self.assertEqual(first.path.parent, self.root)
        self.assertNotEqual(first.path, second.path)
        self.assertNotEqual(first.branch, second.branch)
        self.assertRegex(first.branch, r"^phalanx/[0-9a-f]{64}$")

        (first.path / "source").write_text("committed\n")
        git(first.path, "commit", "-am", "worker checkpoint")
        head = git(first.path, "rev-parse", "HEAD")
        (first.path / "source").write_text("staged\n")
        git(first.path, "add", "source")
        (first.path / "source").write_text("unstaged\n")
        (first.path / "untracked").write_text("untracked\n")
        status = git(first.path, "status", "--porcelain")
        new_manager = WorkspaceManager(self.checkout, self.origin.as_uri(), self.root)
        recovered = self.prepare("../item:α", manager=new_manager)
        self.assertEqual((recovered.path, recovered.branch, recovered.head),
                         (first.path, first.branch, head))
        self.assertTrue(recovered.dirty)
        self.assertEqual(git(first.path, "status", "--porcelain"), status)
        self.assertEqual((first.path / "source").read_text(), "unstaged\n")
        self.assertEqual((first.path / "untracked").read_text(), "untracked\n")
        self.assertEqual((second.path / "source").read_text(), "original\n")
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "")

    def test_rejects_mismatched_remote_and_nested_checkout(self):
        git(self.checkout, "remote", "set-url", "origin", "https://github.com/owner/other")
        with self.assertRaisesRegex(WorkspaceError, "does not match"):
            self.prepare()
        nested = self.checkout / "nested"
        nested.mkdir()
        with self.assertRaisesRegex(WorkspaceError, "worktree root"):
            self.prepare(manager=WorkspaceManager(nested, "https://github.com/owner/other", self.root))
        self.assertFalse(self.root.exists())

    def test_both_branch_formats_keep_stable_full_digest_worktree_keys(self):
        first_id = "a" * 32 + "--raised-answer"
        second_id = "b" * 32 + "--raised-answer"
        first = self.prepare(first_id)
        second = self.prepare(second_id)
        digest = hashlib.sha256(first_id.encode()).hexdigest()
        self.assertEqual(first.branch, f"phalanx/raised-answer-{digest[:12]}")
        self.assertTrue(first.path.name.endswith(f"-{digest}"))
        self.assertEqual(git(first.path, "check-ref-format", "--branch", first.branch), first.branch)
        self.assertNotEqual(first.branch, second.branch)
        self.assertEqual(self.prepare(first_id), first)
        legacy_id = "c" * 32
        legacy = self.prepare(legacy_id)
        legacy_digest = hashlib.sha256(legacy_id.encode()).hexdigest()
        self.assertEqual(legacy.branch, f"phalanx/{legacy_digest}")
        self.assertTrue(legacy.path.name.endswith(f"-{legacy_digest}"))
        self.assertEqual(self.prepare(legacy_id), legacy)

    def test_origin_preparation_verifies_checkout_once_and_preserves_existing_work(self):
        remote = self.directory / "origin.git"
        git(self.directory, "init", "--bare", str(remote))
        git(self.checkout, "remote", "set-url", "origin", str(remote))
        git(self.checkout, "push", str(remote), "main")
        manager = WorkspaceManager(self.checkout, str(remote), self.root)
        for existing in (False, True):
            with self.subTest(existing=existing), patch("phalanx.workspaces.git", wraps=workspaces.git) as calls:
                workspace = manager.prepare_from_origin("item", branch="main")
            checkout_calls = [call.args[1:] for call in calls.call_args_list if call.args[0] == self.checkout]
            self.assertEqual(sum(args[:2] == ("rev-parse", "--show-toplevel")
                                 for args in checkout_calls), 1)
            self.assertEqual(sum(args[:3] == ("config", "--get-all", "remote.origin.url")
                                 for args in checkout_calls), 1)
            self.assertEqual(workspace.head, self.base)
            self.assertEqual(workspace.dirty, existing)
            (workspace.path / "source").write_text("uncommitted work\n")
            git(self.checkout, "commit", "--allow-empty", "-m", "origin advanced")
            git(self.checkout, "push", "origin", "main")
        self.assertEqual(git(self.checkout, "rev-parse", "origin/main"),
                         git(self.checkout, "rev-parse", "main"))
        self.assertEqual((workspace.path / "source").read_text(), "uncommitted work\n")

    def test_origin_preparation_reverifies_each_operation_before_fetch(self):
        self.prepare()
        git(self.checkout, "remote", "set-url", "origin", "https://github.com/owner/other")
        with patch("phalanx.workspaces.git", wraps=workspaces.git) as calls, \
                self.assertRaisesRegex(WorkspaceError, "does not match"):
            self.manager.prepare_from_origin("item", branch="main")
        self.assertFalse(any(call.args[1] == "fetch" for call in calls.call_args_list))

    def test_rejects_workspace_root_inside_checkout_or_git_metadata(self):
        linked = self.directory / "linked"
        git(self.checkout, "worktree", "add", "--detach", str(linked))
        for checkout, root, message in (
            (self.checkout, self.checkout / "workspaces", "mapped checkout"),
            (linked, self.checkout / ".git" / "workspaces", "Git metadata"),
        ):
            manager = WorkspaceManager(checkout, str(self.origin), root)
            with self.assertRaisesRegex(WorkspaceError, message):
                manager.verify_checkout()

    def test_worktree_identity_rejects_each_mismatch(self):
        workspace = self.prepare()
        common = self.checkout / ".git"
        identify = self.manager.worktree_identity
        self.assertEqual(self.manager.inspect("item"), workspace)
        for path, branch, repo in ((self.checkout, workspace.branch, common),
                                   (workspace.path, "phalanx/other", common),
                                   (workspace.path, workspace.branch, self.directory)):
            with self.assertRaisesRegex(WorkspaceError, "identity changed"):
                identify(path, branch, repo)

        # A copied .git pointer reaches the real metadata but not its backlink.
        copy = self.directory / "copy"
        copy.mkdir()
        (copy / ".git").write_bytes((workspace.path / ".git").read_bytes())
        with self.assertRaisesRegex(WorkspaceError, "different checkout"):
            identify(copy, workspace.branch, common)

        # Metadata outside the repo's worktrees directory is refused.
        admin = self.directory / "admin"
        admin.mkdir()
        (admin / "commondir").write_text(f"{common.as_posix()}\n")
        (admin / "HEAD").write_text(f"ref: refs/heads/{workspace.branch}\n")
        (admin / "gitdir").write_text(f"{(copy / '.git').as_posix()}\n")
        (copy / ".git").write_text(f"gitdir: {admin.as_posix()}\n")
        with self.assertRaisesRegex(WorkspaceError, "outside the repo's worktrees"):
            identify(copy, workspace.branch, common)

        # A branch without a commit cannot produce a candidate head.
        git(self.checkout, "update-ref", "-d", f"refs/heads/{workspace.branch}")
        with self.assertRaisesRegex(WorkspaceError, "rev-parse failed"):
            identify(workspace.path, workspace.branch, common)

    def test_rejects_unowned_registration_and_occupied_path(self):
        workspace = self.prepare()
        refs = git(self.checkout, "for-each-ref", "--format=%(refname)",
                   "refs/phalanx/workspaces")
        git(self.checkout, "update-ref", "-d", refs)
        with self.assertRaisesRegex(WorkspaceError, "ownership"):
            self.prepare()
        git(self.checkout, "worktree", "remove", str(workspace.path))
        workspace.path.mkdir()
        (workspace.path / "keep").touch()
        with self.assertRaisesRegex(WorkspaceError, "occupied"):
            self.prepare()
        self.assertTrue((workspace.path / "keep").exists())

    def test_fresh_workspace_commits_without_global_identity_and_keeps_configured_identity(self):
        home = self.directory / "empty-home"
        home.mkdir()
        isolated = {"HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home)}
        with patch.dict(os.environ, isolated):
            workspace = self.prepare("kept")
            self.assertEqual(run_git(workspace.path, "config", "user.name").stdout.decode().strip(),
                             "Phalanx tests")
            for key in ("user.name", "user.email"):
                run_git(self.checkout, "config", "--local", "--unset", key)
            workspace = self.prepare("fresh")
            (workspace.path / "source").write_text("work\n")
            run_git(workspace.path, "commit", "-qam", "first writer commit")
        self.assertEqual(run_git(workspace.path, "log", "-1", "--format=%an <%ae>").stdout.decode().strip(),
                         "{} <{}>".format(*workspaces.FALLBACK_IDENTITY.values()))
        self.assertEqual(run_git(self.checkout, "config", "--local", "user.name").stdout.decode().strip(),
                         workspaces.FALLBACK_IDENTITY["user.name"])

    def test_development_result_refuses_the_unchanged_base_candidate(self):
        workspace = self.prepare()
        with self.assertRaisesRegex(ValueError, "unchanged base.*Nothing was posted"):
            refuse_base_candidate(workspace.head, cwd=workspace.path)
        (workspace.path / "source").write_text("work\n")
        git(workspace.path, "commit", "-qam", "work")
        refuse_base_candidate(git(workspace.path, "rev-parse", "HEAD"), cwd=workspace.path)
        binding = {"id": "e", "item_id": "i", "version": 1, "writer": {"attempt_id": "a"},
                   "state": {"stage": "development", "status": "running"}}
        posted = []

        def api(route, body=None, key=None):
            if route == "/v1/writer":
                return binding
            posted.append(body)
            return {}

        previous = os.getcwd()
        os.chdir(workspace.path)
        try:
            with self.assertRaisesRegex(ValueError, "unchanged base"):
                post_result(api, "a", {"outcome": "succeeded", "candidate": workspace.head})
            post_result(api, "a", {"outcome": "failed", "failure_reason": "x", "candidate": workspace.head})
        finally:
            os.chdir(previous)
        self.assertEqual([body["outcome"] for body in posted], ["failed"])

    def test_rejects_branch_changed_or_registered_elsewhere(self):
        workspace = self.prepare()
        git(workspace.path, "switch", "--detach")
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            self.prepare()
        git(self.checkout, "worktree", "remove", str(workspace.path))
        elsewhere = self.directory / "elsewhere"
        git(self.checkout, "worktree", "add", str(elsewhere), workspace.branch)
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            self.prepare()

    def test_completed_inspection_still_requires_exact_head_owner_and_registration(self):
        workspace = self.prepare()
        branch = "topic/completed"
        git(workspace.path, "branch", "-m", branch)
        def inspect():
            return self.manager.inspect_completed("item", branch=branch, head=workspace.head)

        self.assertEqual(inspect().head, workspace.head)
        with self.assertRaisesRegex(WorkspaceError, "delivered head"):
            self.manager.inspect_completed("item", branch=branch, head="0" * 40)
        refs = git(self.checkout, "for-each-ref", "--format=%(refname)", "refs/phalanx/workspaces")
        git(self.checkout, "update-ref", "-d", refs)
        with self.assertRaisesRegex(WorkspaceError, "ownership"):
            inspect()
        git(self.checkout, "update-ref", refs, workspace.head)
        elsewhere = self.directory / "completed-elsewhere"
        git(self.checkout, "worktree", "move", str(workspace.path), str(elsewhere))
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            inspect()

    def test_completed_inspection_accepts_detached_delivered_head_only_at_its_path(self):
        workspace = self.prepare()
        branch = "topic/completed"
        git(workspace.path, "branch", "-m", branch)
        git(workspace.path, "switch", "-q", "--detach")

        def inspect():
            return self.manager.inspect_completed("item", branch=branch, head=workspace.head)

        self.assertEqual(inspect().head, workspace.head)
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            self.manager.inspect("item")
        with self.assertRaisesRegex(WorkspaceError, "delivered head"):
            self.manager.inspect_completed("item", branch=branch, head="0" * 40)
        elsewhere = self.directory / "branch-elsewhere"
        git(self.checkout, "worktree", "add", "-q", str(elsewhere), branch)
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            inspect()
        git(self.checkout, "worktree", "remove", str(elsewhere))
        git(workspace.path, "switch", "-q", "-c", "topic/other")
        with self.assertRaisesRegex(WorkspaceError, "registration conflicts"):
            inspect()
        git(workspace.path, "switch", "-q", "--detach")
        self.assertEqual(inspect().head, workspace.head)

    def test_reattaches_reserved_branch_without_resetting_tip(self):
        workspace = self.prepare()
        git(workspace.path, "commit", "--allow-empty", "-m", "checkpoint")
        head = git(workspace.path, "rev-parse", "HEAD")
        git(self.checkout, "worktree", "remove", str(workspace.path))
        self.assertEqual(self.prepare().head, head)

    def test_completed_merge_tree_uses_complete_real_commit_objects_not_replacements(self):
        workspace = self.prepare()
        git(workspace.path, "commit", "--allow-empty", "-m", "Identical tree integration")
        head = git(workspace.path, "rev-parse", "HEAD")

        def inspect(merge=workspace.head):
            return self.manager.inspect_completed(
                "item", branch=workspace.branch, head=workspace.head, merge_commit=merge)

        self.assertEqual(inspect().head, head)
        for merge in ("main", "HEAD", "0" * 40, workspace.head[:12],
                      git(workspace.path, "rev-parse", "HEAD^{tree}")):
            with self.subTest(merge=merge), self.assertRaises(WorkspaceError):
                inspect(merge)
        # A mode-only change has the same filenames and bytes but a different complete tree.
        git(workspace.path, "update-index", "--chmod=+x", "source")
        git(workspace.path, "commit", "-m", "Different executable mode")
        changed = git(workspace.path, "rev-parse", "HEAD")
        with self.assertRaisesRegex(WorkspaceError, "exact merge tree"):
            inspect()
        git(workspace.path, "replace", changed, head)
        with self.assertRaisesRegex(WorkspaceError, "exact merge tree"):
            inspect()
        git(workspace.path, "replace", "-d", changed)
        git(workspace.path, "replace", workspace.head, changed)
        with self.assertRaisesRegex(WorkspaceError, "exact merge tree"):
            inspect()
        self.assertEqual(git(workspace.path, "--no-replace-objects", "rev-parse", "HEAD"), changed)

    def test_setup_bypasses_checkout_and_reference_hooks_and_git_env_overrides(self):
        hooks = self.directory / "hooks"
        hooks.mkdir()
        git(self.checkout, "config", "core.hooksPath", hooks.as_posix())
        for name in (
            "post-checkout", "reference-transaction",
        ):
            hook = hooks / name
            hook.write_bytes(b"#!/bin/sh\nprintf 'hook ran\\n' >> hook-ran\n")
            hook.chmod(0o755)
        git(self.checkout, "branch", "control")
        self.assertTrue((self.checkout / "hook-ran").is_file())
        (self.checkout / "hook-ran").unlink()
        with patch.dict(os.environ, {"GIT_DIR": str(self.directory / "bad")}):
            workspace = self.prepare()
        self.assertFalse((self.checkout / "hook-ran").exists())
        self.assertFalse((workspace.path / "hook-ran").exists())
        self.assertFalse(workspace.dirty)

    def test_launch_refuses_an_origin_rewritten_to_another_repository_before_fetching(self):
        other = self.directory / "other.git"
        copytree(self.origin, other)
        before = git(self.checkout, "for-each-ref")
        rewrite = (f"url.{other.as_posix()}.insteadOf", str(self.origin))
        git(self.checkout, "config", *rewrite)
        with self.assertRaisesRegex(WorkspaceError, "insteadof"):
            self.prepare()
        git(self.checkout, "config", "--unset", rewrite[0])
        # A global rewrite is the operator's own, but it must still reach the registered repository.
        global_git_config(self, rewrite)
        with self.assertRaisesRegex(WorkspaceError, "transport resolves to a different repository"):
            self.prepare()
        self.assertEqual(git(self.checkout, "for-each-ref"), before)
        self.assertFalse(self.root.exists())

    def test_launch_verifies_the_origin_again_after_waiting_for_the_lock(self):
        lock = workspaces._git_lock

        def changed_while_waiting(common):
            git(self.checkout, "remote", "set-url", "origin", str(self.directory / "elsewhere"))
            return lock(common)

        with patch.object(workspaces, "_git_lock", side_effect=changed_while_waiting), \
                self.assertRaisesRegex(WorkspaceError, "transport resolves to a different repository"):
            self.prepare()
        self.assertFalse(self.root.exists())
        git(self.checkout, "config", "--unset-all", "remote.origin.url")
        for url in (self.origin, self.directory / "elsewhere"):
            git(self.checkout, "config", "--add", "remote.origin.url", str(url))
        with self.assertRaisesRegex(WorkspaceError, "single nonempty origin URL"):
            self.manager.verify_origin_transport()
        self.assertEqual(git(self.checkout, "for-each-ref", "refs/phalanx"), "")

    def test_concurrent_processes_reuse_one_registration_per_item(self):
        script = (
            "import sys; from pathlib import Path; "
            "from phalanx.workspaces import WorkspaceManager; "
            "checkout, origin, root, item = sys.argv[1:]; "
            "manager = WorkspaceManager(Path(checkout), origin, Path(root)); "
            "print(manager.prepare_from_origin(item, branch='main').path.name)"
        )

        def prepare(item):
            result = subprocess.run(
                [sys.executable, "-c", script, str(self.checkout), str(self.origin), str(self.root), item],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            first, second, *rest = pool.map(prepare, ["a", "b", "a", "b", "a", "b"])
        self.assertNotEqual(first, second)
        self.assertEqual(rest, [first, second, first, second])
        self.assertEqual({entry.name for entry in self.root.iterdir()}, {first, second})
