import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from phalanx.git import run_git
from phalanx.local_checks import CLEANUP_TIMEOUT_SECONDS, kill_tree
from phalanx.workspaces import WorkspaceError, WorkspaceManager
from fixtures import WAIT_SECONDS, git, global_git_config


class GitExecutionTest(unittest.TestCase):
    def test_hung_checkout_probe_bounds_caller_and_stops_only_owned_tree(self):
        with TemporaryDirectory() as root, socket.socket() as listener:
            root = Path(root)
            unrelated = root / "unrelated"
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(WAIT_SECONDS)
            child = ("import socket; "
                     f"connection = socket.create_connection({listener.getsockname()!r}); "
                     "connection.sendall(b'r'); connection.recv(1)")
            script = ("import subprocess, sys; "
                      f"child = subprocess.Popen([sys.executable, '-c', {child!r}]); "
                      "child.wait()")
            original = subprocess.Popen
            processes = []
            connections = []
            launched = []

            def launch(argv, **kwargs):
                if Path(argv[0]).stem != "git":
                    return original(argv, **kwargs)
                process = original([sys.executable, "-c", script], **dict(kwargs, stdout=subprocess.PIPE))
                processes.append(process)
                connection, _ = listener.accept()
                connections.append(connection)
                connection.settimeout(WAIT_SECONDS)
                self.assertEqual(connection.recv(1), b"r")
                launched.append(time.monotonic())
                return process

            sentinel = original([sys.executable, "-c",
                                 "import pathlib, sys; sys.stdin.buffer.read(1); "
                                 f"pathlib.Path({str(unrelated)!r}).touch()"],
                                stdin=subprocess.PIPE)
            try:
                manager = WorkspaceManager(root, "https://github.com/example/repo", root.parent / "work")
                with patch("phalanx.git.subprocess.Popen", side_effect=launch), \
                        patch("phalanx.git.GIT_TIMEOUT_SECONDS", 0.1):
                    with self.assertRaisesRegex(WorkspaceError, "Git rev-parse timed out"):
                        manager.verify_checkout()
                self.assertLess(time.monotonic() - launched[0], 2 * CLEANUP_TIMEOUT_SECONDS + 5)
                self.assertIsNotNone(processes[0].poll())
                # EOF proves no descendant retained the inherited pipe after cleanup.
                self.assertEqual(processes[0].communicate(timeout=CLEANUP_TIMEOUT_SECONDS)[0], b"")
                sentinel.communicate(b"x", timeout=WAIT_SECONDS)
                self.assertTrue(unrelated.exists())
            finally:
                for connection in connections:
                    connection.close()
                for process in [*processes, sentinel]:
                    if process.poll() is None:
                        if process in processes:
                            kill_tree(process)
                        else:
                            process.kill()
                        process.wait(timeout=WAIT_SECONDS)
                    if process.stdout:
                        process.stdout.close()

    def test_files_preserve_bytes_stdin_and_git_environment_isolation(self):
        original = subprocess.Popen

        def launch(argv, **kwargs):
            if "config" in argv:
                return original(argv, **kwargs)
            script = ("import os, sys; assert 'GIT_DIR' not in os.environ; "
                      "sys.stdout.buffer.write(sys.stdin.buffer.read() + b'\\xff'); "
                      "sys.stderr.buffer.write(b'warning')")
            return original([sys.executable, "-c", script], **kwargs)

        with patch.dict(os.environ, {"GIT_DIR": "untrusted"}), \
                patch("phalanx.git.subprocess.Popen", side_effect=launch):
            result = run_git(None, "hash-object", stdin="hello")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"hello\xff", b"warning"))

    def test_launch_errors_remain_caller_errors_even_unchecked(self):
        for failure in (FileNotFoundError("missing git"), OSError("transport failed")):
            with self.subTest(failure=failure), patch("phalanx.git.subprocess.Popen", side_effect=failure):
                with self.assertRaisesRegex(WorkspaceError, "Cannot run Git"):
                    run_git(None, "rev-parse", check=False, error=WorkspaceError)

    def test_wait_errors_and_cancellation_reap_owned_process(self):
        original = subprocess.Popen
        for failure in (OSError("wait failed"), subprocess.SubprocessError("transport failed"),
                        KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                processes = []

                def launch(argv, **kwargs):
                    process = original([sys.executable, "-c", "import time; time.sleep(120)"], **kwargs)
                    processes.append(process)
                    wait = process.wait

                    def interrupted_wait(*args, **options):
                        process.wait = wait
                        raise failure

                    process.wait = interrupted_wait
                    return process

                try:
                    expected = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else WorkspaceError
                    with patch("phalanx.git.subprocess.Popen", side_effect=launch), \
                            self.assertRaises(expected):
                        run_git(None, "rev-parse", check=False, error=WorkspaceError)
                    self.assertIsNotNone(processes[0].poll())
                finally:
                    for process in processes:
                        if process.poll() is None:
                            kill_tree(process)

    def test_broken_ref_is_not_an_absent_ref_even_when_git_exits_one(self):
        with TemporaryDirectory() as root:
            run_git(root, "init", "-q")
            args = ("rev-parse", "--verify", "--quiet", "refs/heads/broken")
            self.assertEqual(run_git(root, *args, check=False, allowed_returncodes=(0, 1)).returncode, 1)
            (Path(root) / ".git" / "refs" / "heads" / "broken").write_text("not-a-ref\n")
            with self.assertRaisesRegex(RuntimeError, "ignoring broken ref"):
                run_git(root, *args, check=False, allowed_returncodes=(0, 1))

    @unittest.skipIf(os.name == "nt", "POSIX signal return codes")
    def test_signal_termination_is_not_an_absent_ref(self):
        original = subprocess.Popen

        def launch(argv, **kwargs):
            return original([sys.executable, "-c",
                             "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"], **kwargs)

        with patch("phalanx.git.subprocess.Popen", side_effect=launch), \
                self.assertRaisesRegex(WorkspaceError, "exit -15"):
            run_git(None, "rev-parse", check=False, allowed_returncodes=(0, 1), error=WorkspaceError)


class RepositoryConfigurationTest(unittest.TestCase):
    """Repository settings cannot choose programs or hosts for a host-side Git call."""

    def setUp(self):
        temp = TemporaryDirectory(prefix="phalanx-git-", ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.marker = self.root / "program-ran"
        script = self.root / "program.sh"
        script.write_text(f"#!/bin/sh\necho ran > '{self.marker.as_posix()}'\nexit 1\n", newline="\n")
        script.chmod(0o755)
        self.program = f"sh '{script.as_posix()}'"
        self.source, self.repo = self.root / "source", self.root / "repo"
        git(self.root, "init", "-q", "-b", "main", str(self.source))
        (self.source / ".gitattributes").write_text("file filter=probe\n")
        (self.source / "file").write_text("text\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "base")
        git(self.root, "clone", "-q", str(self.source), str(self.repo))

    def assert_refused(self, name, *args, path=None):
        config = (self.repo / ".git" / "config").read_bytes()
        with self.assertRaises(WorkspaceError) as caught:
            run_git(path or self.repo, *args, check=False, error=WorkspaceError)
        self.assertIn(name, str(caught.exception))
        self.assertIn("global Git configuration", str(caught.exception))
        self.assertFalse(self.marker.exists())
        self.assertEqual((self.repo / ".git" / "config").read_bytes(), config)

    def test_refuses_each_setting_that_chooses_a_program_or_host(self):
        other = self.source.as_uri()
        for key, value in (
            (f"url.{other}.insteadOf", "https://example.invalid/"),
            (f"url.{other}.pushInsteadOf", "https://example.invalid/"),
            ("protocol.allow", "always"), ("protocol.ext.allow", "always"),
            ("include.path", "more"), ("includeIf.gitdir:/.path", "more"),
            ("core.sshCommand", self.program), ("core.gitProxy", self.program),
            ("core.askPass", self.program), ("core.alternateRefsCommand", self.program),
            ("credential.helper", "!" + self.program),
            ("credential.https://example.invalid.helper", "!" + self.program),
            ("http.proxy", "http://example.invalid"), ("http.https://example.invalid/.proxy", "http://x.invalid"),
            ("http.curloptResolve", "example.invalid:443:127.0.0.1"), ("http.sslVerify", "false"),
            ("remote.origin.uploadpack", self.program), ("remote.origin.vcs", "ext"),
            ("remote.origin.proxy", "http://example.invalid"), ("remote.other.promisor", "true"),
            ("extensions.partialClone", "other"), ("remotes.origin", "origin other"),
            ("fetch.bundleURI", "https://example.invalid/bundle"), ("gc.recentObjectsHook", self.program),
            ("hook.probe.command", self.program), ("tar.zip.command", self.program),
            ("remote.lfsDefault", "other"), ("remote.lfsPushDefault", "other"),
            ("lfs.url", "https://example.invalid"), ("lfs.customtransfer.probe.path", self.program),
            ("core.attributesFile", "//example.invalid/share/attributes"),
            ("core.attributesFile", ":(optional)//example.invalid/share/attributes"),
        ):
            with self.subTest(key=key, value=value):
                config = self.repo / ".git" / "config"
                before = config.read_bytes()
                git(self.repo, "config", key, value)
                section, _, rest = key.partition(".")
                subsection, dot, variable = rest.rpartition(".")
                self.assert_refused(f"{section.lower()}.{subsection}{dot}{variable.lower()}", "fetch", "origin")
                config.write_bytes(before)

    def test_every_configuration_change_is_checked_again(self):
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-q", str(linked))
        git(self.repo, "config", "user.name", "AA")
        config = self.repo / ".git" / "config"
        safe, stat = config.read_bytes(), config.stat()
        for path in (self.repo, linked):
            run_git(path, "fetch", "origin")
            with patch("phalanx.git._check_settings") as check:
                run_git(path, "fetch", "origin")
            check.assert_not_called()
            # The timestamp is restored, so the contents reveal the change.
            unsafe = b'[tar "zip"]\n\tcommand = x\n'
            config.write_bytes(unsafe + safe)
            os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assert_refused("tar.zip.command", "fetch", "origin", path=path)
            config.write_bytes(safe)

    def test_message_hides_a_credential_in_the_setting_name(self):
        git(self.repo, "config", "url.https://user:secret@example.invalid/.insteadOf", "x:")
        with self.assertRaises(WorkspaceError) as caught:
            run_git(self.repo, "rev-parse", "HEAD", error=WorkspaceError)
        self.assertNotIn("secret", str(caught.exception))

    def test_check_does_not_follow_an_included_file(self):
        (self.repo / ".git" / "more").write_text("[broken")
        with open(self.repo / ".git" / "config", "a", encoding="utf-8") as config:
            config.write("[include]\n\tpath = more\n")
        self.assert_refused("include.path", "rev-parse", "HEAD")

    def test_refuses_linked_worktree_settings(self):
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-q", str(linked))
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        git(linked, "config", "--worktree", "core.sshCommand", self.program)
        self.assert_refused("core.sshcommand", "fetch", "origin", path=linked)
        self.assertEqual(run_git(self.repo, "fetch", "origin").returncode, 0)
        git(linked, "config", "--worktree", "--unset", "core.sshCommand")
        git(linked, "config", "--worktree", "remote.origin.url", self.root.as_uri())
        self.assert_refused("remote.origin.url", "fetch", "origin", path=linked)

    def test_filters_are_refused_only_where_git_converts_content(self):
        for driver in ("clean", "smudge", "process"):
            with self.subTest(driver=driver):
                key = f"filter.probe.{driver}"
                git(self.repo, "config", key, self.program)
                for args in (("status",), ("diff",), ("archive", "HEAD"),
                             ("worktree", "add", str(self.root / "scratch"))):
                    self.assert_refused(key, *args)
                self.assertEqual(run_git(self.repo, "fetch", "origin").returncode, 0)
                # Callers that must read such a repository disable the filter on the command line.
                self.assertEqual(run_git(self.repo, "-c", f"{key}=", "status").returncode, 0)
                git(self.repo, "config", "--unset", key)
        self.assertFalse(self.marker.exists())

    def test_status_checks_populated_submodules(self):
        nested = self.repo / "nested"
        git(self.root, "clone", "-q", str(self.source), str(nested))
        head = git(nested, "rev-parse", "HEAD")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{head},nested")
        self.assertEqual(run_git(self.repo, "status").returncode, 0)
        git(nested, "config", "filter.probe.clean", self.program)
        for command in ("status", "diff"):
            self.assert_refused("filter.probe.clean", command)

        git(nested, "config", "--unset", "filter.probe.clean")
        git(nested, "config", "remote.origin.promisor", "true")
        self.assert_refused("remote.origin.promisor", "status")

    def test_status_refuses_a_submodule_redirected_to_an_unchecked_directory(self):
        nested, moved = self.repo / "nested", self.repo / "moved"
        git(self.root, "clone", "-q", str(self.source), str(nested))
        git(self.repo, "update-index", "--add", "--cacheinfo",
            f"160000,{git(nested, 'rev-parse', 'HEAD')},nested")
        git(nested, "config", "core.worktree", nested.as_posix())
        self.assertEqual(run_git(self.repo, "status").returncode, 0)
        moved.mkdir()
        git(nested, "config", "core.worktree", moved.as_posix())
        with self.assertRaisesRegex(WorkspaceError, "core.worktree"):
            run_git(self.repo, "status", error=WorkspaceError)

    def test_missing_objects_are_fetched_only_while_preparing_files(self):
        git(self.source, "config", "uploadpack.allowFilter", "true")
        partial = self.root / "partial"
        git(self.root, "clone", "-q", "--no-checkout", "--filter=blob:none", self.source.as_uri(), str(partial))
        result = run_git(partial, "cat-file", "blob", "HEAD:file", check=False)
        self.assertNotEqual(result.returncode, 0)
        prepared = self.root / "prepared"
        run_git(partial, "worktree", "add", "--detach", str(prepared), "HEAD")
        self.assertEqual((prepared / "file").read_text(), "text\n")

    def test_worktree_files_use_origin_as_the_lfs_remote(self):
        seen = self.root / "remote"
        script = self.root / "smudge.sh"
        script.write_text(f"#!/bin/sh\ngit config branch.main.remote > '{seen.as_posix()}'\ncat\n", newline="\n")
        global_git_config(self, ("filter.probe.smudge", f"sh '{script.as_posix()}'"))
        git(self.repo, "config", "branch.main.remote", "other")
        run_git(self.repo, "worktree", "add", "--detach", str(self.root / "scratch"), "HEAD")
        self.assertEqual(seen.read_text().strip(), "origin")
        # Neither unusual names nor many branches stop preparation.
        with open(self.repo / ".git" / "config", "a", encoding="utf-8") as config:
            config.writelines(f'[branch "{"b" * 100}={index}"]\n\tremote = .\n' for index in range(500))
        run_git(self.repo, "worktree", "add", "--detach", str(self.root / "again"), "HEAD")
        self.assertEqual(seen.read_text().strip(), "origin")

    def test_reused_check_never_covers_a_directory_git_may_use_as_the_repository(self):
        run_git(self.repo, "status")
        (self.repo / "HEAD").write_text("ref: refs/heads/main\n")
        with patch("phalanx.git._check_settings", return_value=None) as check:
            run_git(self.repo, "rev-parse", "HEAD")
        check.assert_called_once()

    def test_hooks_and_file_monitor_do_not_run_and_ordinary_settings_keep_working(self):
        hook = self.repo / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\n{self.program}\n", newline="\n")
        hook.chmod(0o755)
        for key, value in (("core.fsmonitor", self.program), ("credential.useHttpPath", "true"),
                           ("remote.origin.promisor", "true"), ("protocol.version", "2"),
                           ("http.postBuffer", "1048576"), ("user.name", "Someone")):
            git(self.repo, "config", key, value)
        global_git_config(self, ("credential.helper", "!" + self.program),
                          ("core.sshCommand", self.program), ("http.proxy", "http://example.invalid"))
        git(self.source, "commit", "-q", "--allow-empty", "-m", "next")
        run_git(self.repo, "fetch", "origin")
        run_git(self.repo, "status")
        self.assertFalse(self.marker.exists())
        self.assertEqual(run_git(self.repo, "rev-parse", "origin/main").stdout.decode().strip(),
                         git(self.source, "rev-parse", "HEAD"))
        self.assertIn(b"program.sh", run_git(self.repo, "config", "credential.helper").stdout)
