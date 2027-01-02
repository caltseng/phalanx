"""Host tools come only from directories writers cannot change, for every host-side caller."""

from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from phalanx import charter, claude_code, claude_readiness, github, publication, reconciler, tool_path
from phalanx.git import run_git

SUFFIX = ".exe" if os.name == "nt" else ""


class ToolPathTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.worktree = self.root / "worktrees" / "item"
        self.checkout = self.root / "checkout"
        self.current = self.root / "current"
        self.host = self.root / "host"
        for directory in (self.worktree, self.checkout, self.current, self.host):
            directory.mkdir(parents=True)
        self.inherited = tool_path.trusted_path()
        # The fixture itself is in the temp directory, which is never trusted.
        for patch in (mock.patch.object(tool_path, "_temporary_roots", return_value=set()),
                      mock.patch.object(tool_path, "_installed_path", return_value=[]),
                      mock.patch.object(tool_path, "_writer_roots", set()),
                      chdir(self.current)):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)
        self.config = {"worktrees": str(self.worktree.parent), "repositories": {
            "repo": {"checkout": str(self.checkout)}, "unmapped": {}}}
        tool_path.distrust_writer_directories(self.config)

    def plant(self, directory, *names):
        for name in names:
            shutil.copy(sys.executable, directory / (name + SUFFIX))

    def path(self, *entries):
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, entries))})

    def test_planted_tools_are_never_found(self):
        tools = ("gh", "git", "claude")
        for directory in (self.current, self.worktree, self.checkout):
            self.plant(directory, *tools)
        relative = os.path.relpath(self.worktree)
        with self.path("", ".", relative, self.worktree, self.checkout, self.worktree / ".." / "item"):
            for name in (*tools, os.path.join(".", "gh"), str(self.worktree / "gh"), str(self.checkout / "git")):
                with self.subTest(name=name):
                    self.assertIsNone(tool_path.find_tool(name))
            self.assertNotIn("PATH", tool_path.tool_environment())
            with mock.patch("phalanx.publication.subprocess.run") as run:
                with self.assertRaisesRegex(publication.PublicationBlocked, "gh CLI was not found"):
                    publication.run_gh("api", "user")
                with self.assertRaises(FileNotFoundError):
                    github.gh_cli_token()
            run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "Cannot run Git.*git was not found"):
                run_git(None, "--version")
            with mock.patch.object(claude_readiness, "_run") as run:
                checks = claude_readiness.readiness(self.config)["checks"]
            self.assertEqual((checks["claude_cli"], checks["gh_cli"]), ("missing", "missing"))
            run.assert_not_called()

    def test_linked_worktree_is_not_trusted_without_configuration(self):
        linked = self.root / "elsewhere" / "item"
        tools = linked / "tools"
        tools.mkdir(parents=True)
        self.plant(tools, "gh")
        (linked / ".git").write_text("gitdir: unused\n", encoding="utf-8")
        with self.path(tools):
            self.assertIsNone(tool_path.find_tool("gh"))
            self.assertIsNone(tool_path.find_tool(str(tools / "gh")))

    def test_temporary_directory_is_not_trusted(self):
        self.plant(self.host, "gh")
        with self.path(self.host):
            self.assertIsNotNone(tool_path.find_tool("gh"))
            with mock.patch.object(tool_path, "_temporary_roots", return_value={os.path.normcase(self.root)}):
                self.assertIsNone(tool_path.find_tool("gh"))

    @unittest.skipUnless(os.name == "nt", "drives, shares and case-insensitive paths are Windows forms")
    def test_windows_spellings_of_an_excluded_root_are_refused(self):
        share = "\\\\phalanx.invalid\\share"
        # No such server exists, so keep Windows from looking for it.
        with mock.patch.object(tool_path.os.path, "realpath", side_effect=os.path.normpath), \
                mock.patch.object(tool_path.os.path, "isfile", return_value=False):
            for root, entry in ((share, share + "\\bin"), (share + "\\", share), (share, share.upper() + "\\bin"),
                                ("Q:\\", "q:\\bin"), ("Q:\\Trees", "q:/trees/item")):
                with self.subTest(root=root, entry=entry):
                    self.assertFalse(tool_path._trusted(entry, {tool_path._normalized(root)}))
            self.assertTrue(tool_path._trusted("Q:\\TreesX", {tool_path._normalized("Q:\\Trees")}))

    @unittest.skipIf(os.name == "nt", "Windows links need extra privileges")
    def test_links_into_a_worktree_are_followed(self):
        self.plant(self.worktree, "gh")
        linked = self.root / "linked"
        linked.symlink_to(self.worktree, target_is_directory=True)
        (self.host / "gh").symlink_to(self.worktree / "gh")
        with self.path(linked, self.host):
            self.assertIsNone(tool_path.find_tool("gh"))

    def test_host_tool_wins_over_planted_ones_even_if_installed_later(self):
        for directory in (self.current, self.worktree, self.host):
            self.plant(directory, "gh", "claude")
        with self.path(".", self.worktree), mock.patch.object(
                tool_path, "_installed_path", return_value=[str(self.worktree), str(self.host)]):
            for name in ("gh", "claude", str(self.host / "gh")):
                self.assertEqual(Path(tool_path.find_tool(name)).parent, self.host)
            self.assertEqual(tool_path.tool_environment()["PATH"], str(self.host))

    def test_git_and_the_helpers_it_starts_ignore_planted_programs(self):
        for directory in (self.current, self.worktree):
            self.plant(directory, "git")
        for directory in (self.current, self.worktree, self.host):
            helper = directory / "probe-helper"
            helper.write_bytes(f"#!/bin/sh\necho {directory.name}\n".encode())
            helper.chmod(0o755)
        with self.path(".", "", self.worktree, self.host, self.inherited):
            for cwd in (None, self.worktree):
                self.assertTrue(run_git(cwd, "version").stdout.startswith(b"git version"))
                result = run_git(cwd, "-c", "alias.probe=!probe-helper", "probe")
                self.assertEqual(result.stdout.strip(), b"host")

    @unittest.skipUnless(os.name == "nt", "cmd searches the current directory only on Windows")
    def test_windows_terminal_does_not_take_the_client_from_the_worktree(self):
        for directory in (self.worktree, self.host):
            (directory / "probe-client.cmd").write_text(f"@echo {directory.name}\n")
        with self.path(self.host):
            environment = claude_code.writer_environment()
        result = subprocess.run([os.environ["COMSPEC"], "/c", "probe-client"], cwd=self.worktree, env=environment,
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "host")

    @unittest.skipUnless(os.name == "nt", "only Windows stops a process tree with another program")
    def test_git_timeout_cleanup_ignores_a_planted_program(self):
        self.plant(self.current, "taskkill")
        commands, run = [], subprocess.run

        def record(command, **kwargs):
            commands.append(command[0])
            return run(command, **kwargs)

        with mock.patch("phalanx.local_checks.subprocess.run", side_effect=record), \
                self.assertRaisesRegex(RuntimeError, "timed out"):
            run_git(None, "-c", "alias.wait=!sleep 60;:", "wait", timeout=1)
        self.assertEqual([Path(command).parent.name.lower() for command in commands], ["system32"])

    def test_loading_a_config_distrusts_its_worktrees_and_checkouts(self):
        path = self.root / "config.json"
        mapping = {"repo": {"checkout": str(self.checkout), "base_branch": "main"}}
        for load, config in (
                (charter.load_config, {"base_url": "http://127.0.0.1", "charter": "charter.toml",
                                       "worktrees": str(self.worktree.parent), "runtime": "claude-code"}),
                (reconciler.load_reconciler_config, {"base_url": "http://127.0.0.1", "reconciler_id": "r",
                                                     "worktrees": str(self.worktree.parent)})):
            path.write_text(json.dumps({**config, "repositories": mapping}), encoding="utf-8")
            with self.subTest(load=load.__name__), mock.patch.object(tool_path, "_writer_roots", set()), \
                    self.path(self.worktree, self.checkout, self.host):
                load(path)
                self.assertEqual(tool_path.trusted_path(), str(self.host))


if __name__ == "__main__":
    unittest.main()
