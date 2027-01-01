from argparse import Namespace
from contextlib import redirect_stdout
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request, urlopen

from phalanx import deployment, muster, shift
from phalanx.charter import load_charter
from phalanx.__main__ import main
from phalanx.muster import MusterError
from phalanx.file_lock import try_file_lock
from fixtures import WAIT_SECONDS, git


POSTGRES_DSN = "postgres://phalanx:never-print-dsn@127.0.0.1:5432/phalanx"
DEPLOYMENT_PROCESS = """
import os
import signal

from phalanx.__main__ import main

signal.signal(signal.SIGBREAK if os.name == 'nt' else signal.SIGTERM, lambda *_: None)
main()
"""


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.binary = Path(os.environ["PHALANX_TEST_SERVER"]).resolve(strict=True)
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("PHALANX_"):
                del os.environ[key]

    def install(self):
        home = deployment.initialize(self.root / "legacy-muster")
        (home / "private.env").write_text(
            (home / "private.env.example").read_text(encoding="utf-8")
            + "PHALANX_OWNER_TOKEN=" + "o" * 32 + "\n"
            + "PHALANX_RUNNER_TOKEN=" + "r" * 32 + "\n"
            + "PHALANX_GITHUB_TOKEN=example-test-credential\n", encoding="utf-8")
        return home

    def test_new_default_layout_and_no_live_state_or_credentials_created(self):
        with patch.object(deployment.Path, "home", return_value=self.root):
            home = deployment.initialize(port=8765)
        self.assertEqual(home, self.root / ".phalanx_muster")
        config = json.loads((home / "deployment.json").read_text())
        self.assertEqual(config["server"]["port"], 8765)
        self.assertNotIn("engine", config["server"])
        self.assertEqual(Path(config["reconciler_state"]), home / "reconciler")
        self.assertFalse((home / "private.env").exists())
        self.assertFalse((home / "db").exists())
        self.assertFalse((home / "worktrees").exists())
        example = (home / "private.env.example").read_text()
        self.assertIn(str(home / "db" / "phalanx.sqlite3"), example)
        self.assertIn("PHALANX_API_URL=http://127.0.0.1:8765", example)

    def test_init_charter_is_accepted_after_configuring_repositories(self):
        home = self.root / "new-install"
        args = Namespace(deploy_command="init", home=home, api_url=None, port=8000)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(deployment.run_deploy(args), 0)
        path = home / "charter.toml"
        header = " ".join(line.lstrip("# ") for line in path.read_text(encoding="utf-8").splitlines()
                          if line.startswith("#"))
        for label in ("editable owner policy", "default PR target", "review and merge gates",
                      "optimization budget"):
            with self.subTest(label=label):
                self.assertIn(label, header)
        path.write_text(path.read_text(encoding="utf-8").replace(
            "repositories = []", 'repositories = ["repo"]'), encoding="utf-8")
        config = json.loads((home / "shift.json").read_text(encoding="utf-8"))
        config["repositories"] = {"repo": {"checkout": str(self.root / "checkout")}}
        charter = load_charter(config)
        self.assertEqual(charter["repositories"], ["repo"])
        self.assertEqual(charter["shift"], {"max_hours": 24})
        notes = " ".join(charter["notes"].split())
        for requirement in (
                "Core Captain responsibility: progress and outcome accountability",
                "every ordinary scheduled wake and material work event",
                "Take the next useful authorized action and verify its effect",
                "actual stage/progress, dependency, validation, CI/review, integration and merge evidence",
                "not by themselves delivery progress",
                "Protect healthy work and legitimate waits",
                "stale holds/reconciliation", "waiting-fix preference",
                "retain the same writer and Building handoff discipline",
                "concrete reason, responsible actor and next action or resume trigger",
                "Preserve current-execution targets, explicit report/ready/draft ceilings",
                "no new access or bypass",
                "phalanx/prompts/worker.md#merge-decision-publication-and-delivery",
                "When independent final-head review is required, merge directly at the approved exact head without auto-merge or a merge queue entry",
                "Otherwise, enable auto-merge only where permitted and after all applicable gates pass",
                "Any qualified reviewer independent of the author",
                "No native session or person is a universal review dependency",
                "two-round optimization budget",
                "Explicit safety/SLO/resource-contract gates stay hard",
                "supported versioned controls",
                "stage/result, Building release, PR merge and release/deployment events",
                "standing owner deployment authority",
                "fresh validated backup, complete migration rehearsal",
                "Source merge is not a deployed result",
                "Queued wake prompts do not refresh liveness during long turns",
                "heartbeats between bounded coordination batches before staleness",
                "scheduled-wake reconciliation (five minutes, with idle backoff)",
                "server-timed reinforcement and 24-hour handoff"):
            with self.subTest(requirement=requirement):
                self.assertIn(requirement, notes)
        self.assertIn("merging checked_in PRs under repository rules", charter["allowed_actions"][0])
        intake = " ".join(charter["allowed_actions"][2].split())
        for requirement in ("unique current live Captain", "owner-authenticated intake API",
                            "never writer credentials", "owner asks directly", "blocking follow-up",
                            "stable idempotency key", "source recorded"):
            with self.subTest(intake=requirement):
                self.assertIn(requirement, intake)
        now = shift.datetime.now(shift.UTC)
        captain = {"created_at": now.isoformat(), "wake_count": 1000}
        for count in (4, 5, 6):
            with self.subTest(count=count):
                bounds = shift.shift_bounds(dict(captain, compaction_count=count), charter, now)
                self.assertEqual(bounds["handoff_due"], [])
                bounds = shift.shift_bounds(captain, charter, now + timedelta(hours=24))
                self.assertEqual(bounds["handoff_due"], ["shift age reached 24 h"])

    def test_init_refuses_existing_directory_without_touching_contents(self):
        home = self.install()
        before = {path.name: path.read_bytes() for path in home.iterdir()}
        with self.assertRaises(FileExistsError):
            deployment.initialize(home)
        with patch.dict(os.environ, {"PHALANX_HOME": str(home)}):
            with self.assertRaises(FileExistsError):
                deployment.initialize()
        self.assertEqual({path.name: path.read_bytes() for path in home.iterdir()}, before)
        with self.assertRaisesRegex(ValueError, "absolute"):
            deployment.initialize(Path("relative"))
        with self.assertRaises(ValueError):
            deployment.initialize(self.root / "invalid", port=0)
        self.assertFalse((self.root / "invalid").exists())
        with self.assertRaisesRegex(ValueError, "without credentials") as caught:
            deployment.initialize(self.root / "invalid", api_url="https://user:never-print@example.test")
        self.assertNotIn("never-print", str(caught.exception))
        self.assertFalse((self.root / "invalid").exists())

    def test_legacy_json_environment_and_explicit_paths_are_preserved(self):
        home = self.install()
        path = home / "deployment.json"
        config = json.loads(path.read_text())
        legacy = home / "private" / "env.json"
        legacy.parent.mkdir()
        legacy.write_text(json.dumps({
            "PHALANX_DB": str(home / "original.sqlite3"),
            "PHALANX_RUNNER_TOKEN": "private-value",
            "PHALANX_API_URL": "http://127.0.0.1:8765",
        }))
        config["environment_file"] = str(legacy)
        config["reconciler_state"] = str(home / "original-scratch")
        path.write_text(json.dumps(config))
        os.environ["PHALANX_RUNNER_TOKEN"] = "inherited-value"
        actual, env = deployment.configuration(path)
        self.assertEqual(actual, config)
        self.assertEqual(env["PHALANX_DB"], str(home / "original.sqlite3"))
        self.assertEqual(env["PHALANX_RUNNER_TOKEN"], "inherited-value")
        self.assertNotIn("PHALANX_HOME", env)
        self.assertNotIn("PHALANX_DB", os.environ)
        for invalid in (
            '{"UNKNOWN": "do-not-print-this"}',
            '{"PHALANX_RUNNER_TOKEN":"do-not-print-this","PHALANX_RUNNER_TOKEN":"duplicate"}',
            '{"PHALANX_RUNNER_TOKEN":null}',
        ):
            legacy.write_text(invalid)
            with self.subTest(environment=invalid), self.assertRaises(MusterError) as caught:
                deployment.configuration(path)
            self.assertNotIn("do-not-print-this", str(caught.exception))

    def test_server_refuses_missing_database_before_side_effects(self):
        home = self.install()
        config, env = deployment.configuration(home / "deployment.json")
        database = Path(env["PHALANX_DB"])
        with patch.object(deployment.subprocess, "call") as call:
            with self.assertRaisesRegex(ValueError, "missing"):
                deployment.run_service(home / "deployment.json", config, env, "server")
            call.assert_not_called()
            self.assertFalse(database.parent.exists())

    def test_service_and_cli_delegate_arguments_environment_and_exit_code(self):
        home = self.install()
        config, env = deployment.configuration(home / "deployment.json")
        with patch.object(deployment.subprocess, "call", return_value=7) as call:
            self.assertEqual(deployment.run_service(home / "deployment.json", config, env, "reconciler", once=True), 7)
            self.assertEqual(call.call_args.args[0], [
                sys.executable, "-P", "-m", "phalanx", "reconcile", "--config",
                config["reconciler_config"], "--state", config["reconciler_state"], "--once"])
            self.assertEqual(call.call_args.kwargs["env"], env)
            with patch("sys.argv", ["phalanx", "deploy", "cli", "--config",
                                   str(home / "deployment.json"), "--", "shift", "status"]):
                with self.assertRaises(SystemExit) as caught:
                    main()
            self.assertEqual(caught.exception.code, 7)
            self.assertEqual(call.call_args.args[0][-2:], ["shift", "status"])
            self.assertNotIn("PHALANX_RUNNER_TOKEN", os.environ)

    def test_database_removed_during_lock_acquisition_is_not_recreated(self):
        home = self.install()
        config, env = deployment.configuration(home / "deployment.json")
        database = Path(env["PHALANX_DB"])
        database.parent.mkdir()
        database.write_bytes(b"existing database")

        def launch(command, *, env):
            database.unlink()
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=WAIT_SECONDS)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Phalanx server failed", result.stderr)
            return result.returncode

        with patch.object(deployment.subprocess, "call", side_effect=launch):
            self.assertNotEqual(deployment.run_service(home / "deployment.json", config, env, "server", go_binary=self.binary), 0)
        self.assertFalse(database.exists())

    def test_go_child_owns_the_existing_lock(self):
        home = self.install()
        config, env = deployment.configuration(home / "deployment.json")
        database = Path(env["PHALANX_DB"])
        database.parent.mkdir()
        database.write_bytes(b"existing database")
        binary = self.root / "versioned-package" / "phalanx-server.exe"
        binary.parent.mkdir()
        binary.write_bytes(b"synthetic executable")
        with patch("phalanx.file_lock.lock") as lock, \
                patch.object(deployment.subprocess, "call", return_value=7) as call:
            self.assertEqual(deployment.run_service(
                home / "deployment.json", config, env, "server", go_binary=binary), 7)
            call.assert_called_once_with([
                str(binary), "--host", "127.0.0.1", "--port", "8000",
                "--assets", str(binary.parent / "assets")], env=env)
            lock.assert_not_called()
            self.assertEqual(database.read_bytes(), b"existing database")
        for options in ({}, {"go_binary": Path("relative.exe")}):
            with self.subTest(options=options), patch.object(deployment.subprocess, "call") as call:
                with self.assertRaises(ValueError):
                    deployment.run_service(home / "deployment.json", config, env, "server", **options)
                call.assert_not_called()
        with self.assertRaisesRegex(ValueError, "only to the server"):
            deployment.run_service(home / "deployment.json", config, env, "reconciler", go_binary=binary)


    def postgres_install(self):
        home = self.install()
        env_file = home / "private.env"
        lines = [line for line in env_file.read_text(encoding="utf-8").splitlines()
                 if not line.startswith("PHALANX_DB=")]
        env_file.write_text("\n".join(lines + [
            "PHALANX_STORAGE=postgres", "PHALANX_POSTGRES_DSN=" + POSTGRES_DSN,
            "PHALANX_PG_MAX_CONNECTIONS=4"]) + "\n", encoding="utf-8")
        binary = self.root / "versioned-package" / "phalanx-server.exe"
        binary.parent.mkdir()
        binary.write_bytes(b"synthetic executable")
        return home, binary

    def test_postgres_server_holds_deployment_lock_and_keeps_dsn_private(self):
        home, binary = self.postgres_install()
        path = home / "deployment.json"
        config, env = deployment.configuration(path)
        self.assertNotIn("PHALANX_DB", env)
        lock = path.resolve().with_name("deployment.json.service.lock")

        def launch(command, *, env):
            with try_file_lock(lock) as competing:
                self.assertFalse(competing)
            self.assertNotIn(POSTGRES_DSN, " ".join(command))
            self.assertEqual(env["PHALANX_POSTGRES_DSN"], POSTGRES_DSN)
            return 7

        with patch.object(deployment.subprocess, "call", side_effect=launch) as call:
            self.assertEqual(deployment.run_service(path, config, env, "server", go_binary=binary), 7)
            self.assertEqual(call.call_args.args[0], [
                str(binary), "--host", "127.0.0.1", "--port", "8000",
                "--assets", str(binary.parent / "assets")])
        self.assertFalse((home / "db").exists())
        with try_file_lock(lock) as held, patch.object(deployment.subprocess, "call") as call:
            self.assertTrue(held)
            with self.assertRaisesRegex(ValueError, "already serves"):
                deployment.run_service(path, config, env, "server", go_binary=binary)
            call.assert_not_called()
        with patch.object(deployment.subprocess, "call", return_value=0) as call:
            deployment.run_service(path, config, env, "reconciler")
            self.assertNotIn("PHALANX_POSTGRES_DSN", call.call_args.kwargs["env"])
        with patch.object(deployment.subprocess, "call", return_value=0) as call:
            deployment.run_deploy(Namespace(
                deploy_command="cli", config=path, home=None, arguments=["--", "shift", "status"]))
            client = call.call_args.kwargs["env"]
            self.assertFalse(any(POSTGRES_DSN in value for value in client.values()))
            self.assertFalse({"PHALANX_POSTGRES_DSN", "PHALANX_PG_MAX_CONNECTIONS",
                              "PHALANX_PG_BIN"} & set(client))
            self.assertEqual(client["PHALANX_STORAGE"], "postgres")

    def test_go_rejects_invalid_storage_for_check_and_run_without_printing_dsn(self):
        home, _ = self.postgres_install()
        path = home / "deployment.json"
        config, env = deployment.configuration(path)
        config["server"]["go_binary"] = str(self.binary)
        sqlite = {key: value for key, value in env.items() if key != "PHALANX_STORAGE"}
        sqlite["PHALANX_DB"] = str(self.root / "phalanx.sqlite3")
        Path(sqlite["PHALANX_DB"]).touch()
        cases = (
            ({**env, "PHALANX_DB": sqlite["PHALANX_DB"]}, "conflicts"),
            ({key: value for key, value in env.items() if key != "PHALANX_POSTGRES_DSN"},
             "requires"),
            ({**env, "PHALANX_STORAGE": "mysql"}, "sqlite or postgres"),
            ({**env, "PHALANX_PG_MAX_CONNECTIONS": "0"}, "positive"),
            (sqlite, "conflict with SQLite"),
        )

        def launch(command, *, env):
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=WAIT_SECONDS)
            self.assertIn(message, result.stderr)
            self.assertNotIn(POSTGRES_DSN, result.stdout + result.stderr)
            return result.returncode

        lock = path.with_name("deployment.json.service.lock")
        with patch.object(deployment.subprocess, "call", side_effect=launch):
            for case_env, message in cases:
                with self.subTest(message=message), patch.object(
                        deployment, "configuration", return_value=(config, case_env)):
                    self.assertNotEqual(deployment.run_deploy(Namespace(
                        deploy_command="check", config=path, home=None)), 0)
            self.assertFalse(lock.exists())
            for case_env, message in cases:
                with self.subTest(message=message):
                    self.assertNotEqual(deployment.run_service(path, config, case_env, "server"), 0)
        with try_file_lock(lock) as acquired:
            self.assertTrue(acquired)

        with patch.object(deployment.subprocess, "call") as call:
            with self.assertRaisesRegex(ValueError, "loopback"):
                deployment.run_service(path, config, {**env, "PHALANX_LISTEN_MODE": "container"}, "server")
            call.assert_not_called()

    def test_server_only_settings_stay_out_of_direct_client_environment(self):
        home, _ = self.postgres_install()
        muster.load_environment(home)
        self.assertIn("PHALANX_OWNER_TOKEN", os.environ)
        for key in ("PHALANX_STORAGE", "PHALANX_POSTGRES_DSN", "PHALANX_PG_MAX_CONNECTIONS"):
            self.assertNotIn(key, os.environ)

    def test_server_requires_packaged_binary_without_rewriting_config(self):
        home = self.install()
        path = home / "deployment.json"
        config = json.loads(path.read_text())
        path.write_text(json.dumps(config))
        actual, env = deployment.configuration(path)
        database = Path(env["PHALANX_DB"])
        database.parent.mkdir()
        database.write_bytes(b"existing database")
        before = path.read_bytes()
        with patch.object(deployment.subprocess, "call") as call:
            with self.assertRaisesRegex(ValueError, "absolute packaged"):
                deployment.run_service(path, actual, env, "server")
            call.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(database.read_bytes(), b"existing database")

    def test_read_only_check_has_no_service_or_database_side_effects(self):
        home = self.install()
        path = home / "deployment.json"
        config = json.loads(path.read_text())
        config["server"]["go_binary"] = str(self.binary)
        path.write_text(json.dumps(config))
        args = Namespace(deploy_command="check", config=path, home=None)
        with redirect_stdout(io.StringIO()) as output:
            self.assertNotEqual(deployment.run_deploy(args), 0)
            database = home / "db" / "phalanx.sqlite3"
            self.assertFalse(database.parent.exists())
            database.parent.mkdir()
            database.write_bytes(b"identity")
            before = {str(p): p.read_bytes() for p in home.rglob("*") if p.is_file()}
            self.assertEqual(deployment.run_deploy(args), 0)
            self.assertNotIn("example-test-credential", output.getvalue())
            self.assertEqual({str(p): p.read_bytes() for p in home.rglob("*") if p.is_file()}, before)

    def test_invalid_config_and_environment_never_launch_anything(self):
        home = self.install()
        path = home / "deployment.json"
        config = json.loads(path.read_text())
        for invalid in (
            {**config, "environment_file": "relative.env"},
            {**config, "server": {"host": "0.0.0.0", "port": 8000}},
            {**config, "server": {"host": "127.0.0.1", "port": True}},
            {**config, "server": {"host": "127.0.0.1", "port": 8000, "engine": None}},
            {**config, "server": {"host": "127.0.0.1", "port": 8000, "go_binary": "relative"}},
            {**config, "token": "never-display"},
        ):
            path.write_text(json.dumps(invalid))
            with self.subTest(config=invalid), self.assertRaises(ValueError) as caught:
                deployment.configuration(path)
            self.assertNotIn("never-display", str(caught.exception))
        path.write_text('{"environment_file":"first","environment_file":"never-display"}')
        with self.assertRaisesRegex(ValueError, "Invalid deployment configuration") as caught:
            deployment.configuration(path)
        self.assertNotIn("never-display", str(caught.exception))

    def test_isolated_server_bootstrap_identity_restart_and_single_owner(self):
        home = self.install()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        path = home / "deployment.json"
        config = json.loads(path.read_text())
        config["server"]["port"] = port
        config["server"].update(go_binary=str(self.binary))
        path.write_text(json.dumps(config))
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        _, server_env = deployment.configuration(path)
        initialized = subprocess.run(
            [str(self.binary), "initialize"],
            env=server_env, capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        # A reviewed package's assets are selected alongside its binary.
        assets = self.binary.parent / "assets"
        self.assertTrue(assets.is_dir())
        command = [sys.executable, "-m", "phalanx", "deploy", "run",
                   "--config", str(path), "server"]
        url = f"http://127.0.0.1:{port}"
        for _first in (True, False):
            with (home / "service-test.log").open("w+") as log:
                process = subprocess.Popen(
                    [sys.executable, "-c", DEPLOYMENT_PROCESS, *command[3:]],
                    env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                    start_new_session=os.name != "nt")
                try:
                    deadline = time.monotonic() + WAIT_SECONDS
                    while True:
                        if process.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urlopen(url + "/health", timeout=1) as response:
                                self.assertEqual(json.load(response), {"status": "ok"})
                            break
                        except (OSError, URLError):
                            if time.monotonic() >= deadline:
                                log.seek(0)
                                self.fail("Isolated deployment server did not become healthy:\n" + log.read())
                            time.sleep(0.1)
                    request = Request(url + "/v1/muster/status",
                                      headers={"Authorization": "Bearer " + "r" * 32})
                    with urlopen(request, timeout=WAIT_SECONDS) as response:
                        snapshot = json.load(response)
                    self.assertEqual(snapshot["identity"]["home"], str(home))
                    self.assertEqual(snapshot["writers"], [])
                    duplicate = subprocess.run(command, env=env, capture_output=True,
                                               text=True, timeout=WAIT_SECONDS)
                    self.assertNotEqual(duplicate.returncode, 0)
                    self.assertIn("sole server ownership", duplicate.stderr)
                finally:
                    if process.poll() is None:
                        if os.name == "nt":
                            process.send_signal(signal.CTRL_BREAK_EVENT)
                        else:
                            os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=30)
                        raise
                log.seek(0)
                self.assertNotIn("server failed", log.read())
                self.assertEqual(process.returncode, 0)
                with try_file_lock(home / "db" / "phalanx.sqlite3.service.lock") as locked:
                    self.assertTrue(locked, "Stopped deployment retained its service lock")
        self.assertTrue((home / "db" / "phalanx.sqlite3").is_file())


@unittest.skipUnless(os.name == "nt", "Windows prepared npm environment wrapper")
class ChecksWrapperTest(unittest.TestCase):
    def test_normalized_hash_isolated_modules_arguments_and_exit_status(self):
        import ctypes
        from ctypes import wintypes

        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment = root / "prepared environment"
            tree = root / "worktree"
            environment.mkdir()
            tree.mkdir()
            (environment / "node_modules").mkdir()
            (environment / "node_modules" / "sentinel").write_text("legacy")
            lock = '{"lockfileVersion":3}\n'
            (environment / "lock.sha256").write_text(hashlib.sha256(lock.encode()).hexdigest())
            (tree / "package-lock.json").write_bytes(lock.replace("\n", "\r\n").encode())
            probe = tree / "probe.py"
            probe.write_text(
                "import os,sys\nfrom pathlib import Path\n"
                "browsers = Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'])\nprint(browsers)\n"
                "modules = Path.cwd() / 'node_modules'\n"
                "sentinel = modules / 'sentinel'\n"
                "source = browsers.parent\n"
                "kind = sentinel.read_text()\n"
                "print(kind)\n"
                "sentinel.unlink()\n"
                "if kind == 'managed': source = source.with_name(source.name + '.phalanx-npm')\n"
                "stamp = source / 'lock.sha256'\n"
                "try:\n    stamp.rename(stamp.with_suffix('.retired'))\n"
                "except PermissionError:\n    print('stamp protected during check')\n"
                "print(sys.argv[1])\nsys.exit(7)\n")
            script = Path(__file__).resolve().parents[1] / "scripts" / "checks.ps1"
            command = ["powershell", "-NoProfile", "-File", str(script),
                       "-EnvironmentRoot", str(environment), sys.executable, str(probe), "two words"]
            git(tree, "init")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "New-Item -ItemType Junction -Path node_modules -Target $env:PREPARED_MODULES | Out-Null"],
                cwd=tree, env={**os.environ, "PREPARED_MODULES": str(environment / "node_modules")},
                check=True)
            result = subprocess.run(command, cwd=tree, capture_output=True, text=True)
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertIn(str(environment / "ms-playwright"), result.stdout)
            self.assertIn("two words", result.stdout)
            self.assertIn("stamp protected during check", result.stdout)
            self.assertFalse((tree / "node_modules").exists())
            self.assertEqual((environment / "node_modules" / "sentinel").read_text(), "legacy")
            short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
            short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
            short_path.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32768)
            count = short_path(str(environment), buffer, len(buffer))
            if not 0 < count < len(buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            command[5] = buffer.value
            managed = environment.with_name(environment.name + ".phalanx-npm")
            (managed / "node_modules").mkdir(parents=True)
            (managed / "node_modules" / "sentinel").write_text("managed")
            new_lock = '{"lockfileVersion":3,"name":"new"}\n'
            (managed / "lock.sha256").write_text(hashlib.sha256(new_lock.encode()).hexdigest())
            owner = '"0123456789abcdef0123456789abcdef"'
            (environment / ".phalanx-npm-owner").write_text(owner, encoding="ascii")
            (managed / ".phalanx-npm-owner").write_text('"different-owner"', encoding="ascii")
            (tree / "package-lock.json").write_text(new_lock)
            result = subprocess.run(command, cwd=tree, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 7)
            self.assertIn("checks env stale", result.stderr)
            self.assertFalse((tree / "node_modules").exists())
            (managed / ".phalanx-npm-owner").write_text(owner, encoding="ascii")
            (managed / "managed-checks.json").write_text('{"runtime":null,"review":null,"playwright":null}')
            result = subprocess.run(command, cwd=tree, capture_output=True, text=True)
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertIn("stamp protected during check", result.stdout)
            self.assertIn("managed", result.stdout)
            self.assertFalse((tree / "node_modules").exists())
            self.assertEqual((managed / "node_modules" / "sentinel").read_text(), "managed")
            (tree / "package-lock.json").write_text("changed")
            result = subprocess.run(command, cwd=tree, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("stale", result.stderr)
            (tree / "package-lock.json").write_text(lock)
            (tree / "node_modules").mkdir()
            (tree / "node_modules" / "preserve").write_text("local state")
            git(tree, "add", "-f", "node_modules/preserve")
            for overrides in ({}, {"GIT_LITERAL_PATHSPECS": "1"}, {"GIT_INDEX_FILE": str(root / "other-index")}):
                with self.subTest(overrides=overrides):
                    result = subprocess.run(command, cwd=tree, capture_output=True, text=True,
                                            env={**os.environ, **overrides})
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("Git tracks node_modules", result.stderr)
                    self.assertEqual((tree / "node_modules" / "preserve").read_text(), "local state")

    def test_moves_untracked_modules_and_refuses_a_concurrent_copy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment, tree = root / "checks", root / "worktree"
            (environment / "node_modules").mkdir(parents=True)
            (environment / "node_modules" / "prepared").write_text("prepared")
            modules = tree / "node_modules"
            modules.mkdir(parents=True)
            (modules / "stale").write_text("keep")
            (tree / ".gitignore").write_text("node_modules/\n")
            git(tree, "init")
            lock = '{"lockfileVersion":3}\n'
            (tree / "package-lock.json").write_text(lock)
            (environment / "lock.sha256").write_text(hashlib.sha256(lock.encode()).hexdigest())
            script = Path(__file__).resolve().parents[1] / "scripts" / "checks.ps1"
            command = ["powershell", "-NoProfile", "-File", str(script),
                       "-EnvironmentRoot", str(environment), sys.executable]
            probe = root / "probe.py"
            probe.write_text(
                "from pathlib import Path\nimport time\n"
                "assert Path('node_modules/prepared').read_text() == 'prepared'\n"
                "assert not Path('node_modules/stale').exists()\n"
                "Path('ready').touch()\n"
                "while not Path('release').exists(): time.sleep(0.02)\n"
                "assert Path('node_modules/prepared').read_text() == 'prepared'\n")
            with subprocess.Popen(command + [str(probe)], cwd=tree, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as first:
                try:
                    deadline = time.monotonic() + WAIT_SECONDS
                    while not (tree / "ready").exists() and first.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue((tree / "ready").exists(), "First check did not stage its copy")
                    second = subprocess.run(command + ["-c", "raise SystemExit(77)"], cwd=tree,
                                            capture_output=True, text=True, timeout=WAIT_SECONDS)
                    self.assertEqual(second.returncode, 1, second.stdout + second.stderr)
                    self.assertIn("another check may be running", second.stderr)
                    self.assertTrue((modules / "prepared").is_file())
                finally:
                    (tree / "release").touch()
                    try:
                        stdout, stderr = first.communicate(timeout=WAIT_SECONDS)
                    except subprocess.TimeoutExpired:
                        first.kill()
                        first.communicate()
                        raise
            self.assertEqual(first.returncode, 0, stdout + stderr)
            backup, = tree.glob(".phalanx-stale-node-modules-*")
            self.assertIn(str(backup), stderr)
            self.assertEqual((backup / "stale").read_text(), "keep")
            self.assertFalse(modules.exists())
            modules.write_text("unsafe file")
            result = subprocess.run(command + ["-c", "raise SystemExit(77)"], cwd=tree,
                                    capture_output=True, text=True, timeout=WAIT_SECONDS)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Unsafe node_modules", result.stderr)
            self.assertEqual(modules.read_text(), "unsafe file")

    def test_documented_shim_forwards_arguments_and_exact_exit_code(self):
        root_path = Path(__file__).resolve().parents[1]
        docs = (root_path / "docs" / "direct-path.md").read_text(encoding="utf-8")
        shim = re.search(r"```powershell\n(.*?)```", docs, re.DOTALL).group(1)
        wrapper = str(root_path / "scripts" / "checks.ps1")
        self.assertIn(r"C:\muster\phalanx\scripts\checks.ps1", shim)
        shim = shim.replace(r"C:\muster\phalanx\scripts\checks.ps1", wrapper)

        def quote(value):
            return "'" + str(value).replace("'", "''") + "'"

        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment = root / "env"
            tree = root / "worktree"
            (environment / "node_modules").mkdir(parents=True)
            tree.mkdir()
            lock = '{"lockfileVersion":3}\n'
            (environment / "lock.sha256").write_text(hashlib.sha256(lock.encode()).hexdigest())
            (tree / "package-lock.json").write_text(lock)
            (environment / "checks.ps1").write_text(shim, encoding="utf-8")
            probe = root / "probe.py"
            probe.write_text(
                "import sys\nprint(sys.argv[1:])\nprint('probe warning', file=sys.stderr)\n"
                "sys.exit(int(sys.argv[-1]))\n")
            # The writer's own scope assigns LASTEXITCODE; the wrapper must still report the command's code.
            driver = root / "driver.ps1"
            driver.write_text(
                "$LASTEXITCODE = 0\n"
                f"& {quote(environment / 'checks.ps1')} {quote(sys.executable)} {quote(probe)} "
                "-e 'a b' -EnvironmentRoot -Env $env:CHECKS_EXIT *> $env:CHECKS_LOG\n"
                "\"exit=$global:LASTEXITCODE\"\nexit $global:LASTEXITCODE\n", encoding="utf-8")
            log = root / "checks.log"
            for code in (0, 7):
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-File", str(driver)], cwd=tree,
                    env={**os.environ, "CHECKS_EXIT": str(code), "CHECKS_LOG": str(log)},
                    capture_output=True, text=True)
                output = log.read_text(encoding="utf-16")
                self.assertEqual(result.returncode, code, output + result.stdout + result.stderr)
                self.assertIn(f"['-e', 'a b', '-EnvironmentRoot', '-Env', '{code}']", output)
                self.assertIn("probe warning", output)
                self.assertIn(f"exit={code}", result.stdout)
                self.assertFalse((tree / "node_modules").exists())
                self.assertEqual(list(tree.glob(".phalanx-checks-*")), [])

    def test_npm_ci_uses_root_and_matching_nested_modules_and_cleans_up(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment, tree = root / "checks", root / "worktree"
            environment.mkdir()
            managed = environment.with_name(environment.name + ".phalanx-npm")
            project, keys = tree / "trainyobrain" / "make-10", tree / "keys"
            prepared_project = managed / "projects" / "trainyobrain!make-10"
            project.mkdir(parents=True)
            keys.mkdir()
            (environment / "nested-npm-projects.txt").write_text("trainyobrain/make-10\nkeys\n")
            for directory in (environment, managed):
                directory.mkdir(exist_ok=True)
                (directory / ".phalanx-npm-owner").write_text('"' + "a" * 32 + '"')
            for workspace, prepared, name in (
                (tree, managed, "root"), (project, prepared_project, "nested"),
                (keys, managed / "projects" / "keys", "keys"),
            ):
                lock = f'{{"name":"{name}","lockfileVersion":3}}\n'
                (workspace / "package-lock.json").write_bytes(lock.replace("\n", "\r\n").encode("utf-8-sig"))
                modules = prepared / "node_modules" / "fixture"
                modules.mkdir(parents=True)
                (modules / "index.js").write_text(f"module.exports = '{name}'")
                (prepared / "lock.sha256").write_text(hashlib.sha256(lock.encode()).hexdigest())
                (workspace / "probe.cjs").write_text(
                    "console.log(require('fixture'), process.argv.slice(2).join(' '));")
            node = Path(shutil.which("node.exe")).parent
            (environment / "node-runtime.txt").write_text(str(node), encoding="utf-8")
            abi = subprocess.check_output(
                [str(node / "node.exe"), "-p", "[process.platform,process.arch,process.versions.modules].join('-')"],
                text=True).strip()
            metadata = {"runtime": abi, "review": None, "playwright": None}
            (managed / "managed-checks.json").write_text(json.dumps(metadata))
            (tree / "package.json").write_text(json.dumps({"scripts": {
                "ci": "npm run build -- --with-trainyobrain && npm --prefix trainyobrain/make-10 test "
                      "&& npm --prefix keys test",
                "build": "node probe.cjs",
            }}))
            (project / "package.json").write_text('{"scripts":{"test":"node probe.cjs test:make-10"}}')
            (keys / "package.json").write_text('{"scripts":{"test":"node probe.cjs project-keys"}}')
            script = Path(__file__).resolve().parents[1] / "scripts" / "checks.ps1"
            command = ["powershell", "-NoProfile", "-File", str(script),
                       "-EnvironmentRoot", str(environment), "npm.cmd", "run", "ci"]
            env = dict(os.environ)
            fallback = root / "other-node"
            fallback.mkdir()
            (fallback / "npm.cmd").write_text("@exit /b 99\n")
            (fallback / "node.exe").touch()
            env["PATH"] = os.pathsep.join([str(fallback)] + [
                part for part in env["PATH"].split(os.pathsep) if Path(part.strip('"')) != node])

            def run():
                return subprocess.run(command, cwd=tree, env=env, capture_output=True, text=True)

            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("root --with-trainyobrain", result.stdout)
            self.assertIn("nested test:make-10", result.stdout)
            self.assertIn("keys project-keys", result.stdout)
            self.assertFalse((tree / "node_modules").exists())
            self.assertFalse((project / "node_modules").exists())
            self.assertFalse((keys / "node_modules").exists())

            git(tree, "init", "-b", "reviewed")
            git(tree, "add", ".")
            git(tree, "commit", "-m", "Approved npm project")
            review = {"branch": "reviewed", "head": git(tree, "rev-parse", "HEAD")}
            candidate = managed.with_name(managed.name + "-candidate")
            shutil.copytree(managed, candidate)
            (candidate / "projects" / "trainyobrain!make-10" / "node_modules" / "fixture" /
             "index.js").write_text("module.exports = 'candidate'")
            (candidate / "managed-checks.json").write_text(json.dumps({**metadata, "review": review}))
            (environment / "reviewed-candidate.json").write_text(json.dumps(review))
            base_stamp = prepared_project / "lock.sha256"
            base_digest = base_stamp.read_bytes()
            base_stamp.write_text("0" * 64)
            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("candidate test:make-10", result.stdout)
            git(tree, "commit", "--allow-empty", "-m", "Advance without changing locks")
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("checks env stale", result.stderr)
            base_stamp.write_bytes(base_digest)

            nested_lock = project / "package-lock.json"
            original = nested_lock.read_bytes()
            nested_lock.write_text("changed")
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("configured nested package-lock.json differs", result.stderr)
            self.assertNotIn("--with-trainyobrain", result.stdout)

            nested_lock.write_bytes(original)
            local = project / "node_modules" / "keep"
            local.parent.mkdir()
            local.write_text("local")
            git(tree, "add", "-f", "trainyobrain/make-10/node_modules/keep")
            result = run()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Git tracks node_modules", result.stderr)
            self.assertEqual(local.read_text(), "local")
            self.assertFalse((tree / "node_modules").exists())
            self.assertEqual(list(tree.rglob(".phalanx-checks-*")), [])
            git(tree, "rm", "-f", "--", "trainyobrain/make-10/node_modules/keep")

            driver = root / "lock-root.ps1"
            driver.write_text(
                "$ErrorActionPreference = 'Stop'\n"
                "function Lock-RootModules {\n"
                "    $script:held = [IO.File]::Open("
                "(Join-Path $PWD.Path 'node_modules\\fixture\\index.js'), 'Open', 'Read', 'Read')\n"
                "}\n"
                "try { & $env:CHECKS_WRAPPER -EnvironmentRoot $env:CHECKS_ENV Lock-RootModules }\n"
                "finally { if ($script:held) { $script:held.Dispose() } }\n",
                encoding="utf-8")
            result = subprocess.run(
                ["powershell", "-NoProfile", "-File", str(driver)], cwd=tree,
                env={**env, "CHECKS_WRAPPER": str(script), "CHECKS_ENV": str(environment)},
                capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Could not clean up prepared npm copies", result.stderr)
            self.assertTrue((tree / "node_modules" / "fixture" / "index.js").exists())
            self.assertFalse((project / "node_modules").exists())
            self.assertFalse((keys / "node_modules").exists())
            self.assertEqual(list(tree.rglob(".phalanx-checks-*")), [])

    def test_candidate_requires_a_current_approval_and_refuses_linked_modules(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment, tree = root / "heartbeat", root / "worktree"
            environment.mkdir()
            tree.mkdir()
            candidate = root / "heartbeat.phalanx-npm-candidate"
            modules = candidate / "node_modules"
            modules.mkdir(parents=True)
            (modules / "sentinel").write_text("candidate")
            for directory in (environment, candidate):
                (directory / ".phalanx-npm-owner").write_text('"' + "a" * 32 + '"')
            lock = b'{"lockfileVersion":3,"name":"candidate"}\n'
            (tree / "package-lock.json").write_bytes(lock)
            (candidate / "lock.sha256").write_text(hashlib.sha256(lock).hexdigest())
            metadata = candidate / "managed-checks.json"
            script = Path(__file__).resolve().parents[1] / "scripts" / "checks.ps1"
            probe = root / "probe.py"
            probe.write_text("from pathlib import Path\nprint(Path('node_modules/sentinel').read_text())\n")
            command = ["powershell", "-NoProfile", "-File", str(script),
                       "-EnvironmentRoot", str(environment), sys.executable, str(probe)]

            def run():
                return subprocess.run(command, cwd=tree, capture_output=True, text=True)

            approval = environment / "reviewed-candidate.json"
            review = {"branch": "candidate", "head": "a" * 40}
            runtime = {"runtime": None, "review": review, "playwright": None}
            approval.write_text(json.dumps(review))
            self.assertIn("missing managed metadata", run().stderr)
            metadata.write_text(json.dumps(runtime))
            approval.write_text(json.dumps({"branch": "candidate", "head": "b" * 40}))
            self.assertIn("checks env stale", run().stderr)
            for other in ({"head": review["head"]}, {**review, "branch": "other"}):
                approval.write_text(json.dumps(other))
                self.assertIn("checks env stale", run().stderr)
            approval.write_text(json.dumps(review))
            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("candidate", result.stdout)
            self.assertFalse((tree / "node_modules").exists())
            metadata.write_text(json.dumps({**runtime, "runtime": "win32-x64-000"}))
            self.assertIn("different Node platform or ABI", run().stderr)
            descriptor = '{"browsers":[{"name":"chromium","revision":"1234"}]}'
            baseline = environment / ".phalanx-playwright-browsers.json"
            baseline.write_text(json.dumps(descriptor))
            relative = "chromium-1234/chrome-win64/chrome.exe"
            browser = environment / "ms-playwright" / relative
            browser.parent.mkdir(parents=True)
            browser.write_bytes(b"prepared executable")
            metadata.write_text(json.dumps({**runtime, "playwright": {
                "descriptor_sha256": hashlib.sha256(descriptor.encode()).hexdigest(),
                "installed": [relative],
            }}))
            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            baseline.write_text(json.dumps({"operator_descriptor": descriptor}))
            legacy = environment / "node_modules" / "playwright-core" / "browsers.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text('{"browsers":[{"name":"chromium","revision":"1233"}]}')
            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            legacy.unlink()
            result = run()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            browser.unlink()
            self.assertIn("Playwright browser cache changed or is missing", run().stderr)
            metadata.write_text(json.dumps(runtime))
            original = modules.rename(candidate / "original")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "New-Item -ItemType Junction -Path node_modules -Target $env:PREPARED_MODULES | Out-Null"],
                cwd=candidate, env={**os.environ, "PREPARED_MODULES": str(original)}, check=True)
            self.assertIn("prepared node_modules contains a linked directory", run().stderr)
            self.assertEqual((original / "sentinel").read_text(), "candidate")
            self.assertFalse((tree / "node_modules").exists())

    def test_native_checks_invoke_npm_with_the_node_that_was_probed(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment, tree, decoy = root / "heartbeat", root / "worktree", root / "other-node"
            managed = root / "heartbeat.phalanx-npm"
            for directory in (environment, tree, decoy, managed):
                directory.mkdir()
            (managed / "node_modules").mkdir()
            owner = '"' + "a" * 32 + '"'
            for directory in (environment, managed):
                (directory / ".phalanx-npm-owner").write_text(owner)
            lock = b'{"lockfileVersion":3}\n'
            (tree / "package-lock.json").write_bytes(lock)
            (managed / "lock.sha256").write_text(hashlib.sha256(lock).hexdigest())
            node = shutil.which("node.exe")
            self.assertIsNotNone(node, "a Node runtime is required for native npm check tests")
            # Use the installed toolchain: on CI, another process sometimes still had a copied
            # node.exe open at cleanup (docs/flaky-tests.md). An empty node.exe comes first on
            # PATH, so the checks fail unless they pick the Node beside npm.
            node = Path(node)
            npm = node.with_name("npm.cmd")
            self.assertTrue(npm.is_file(), "npm must be installed beside node.exe")
            (decoy / "node.exe").touch()
            runtime = subprocess.check_output(
                [str(node), "-p", "[process.platform,process.arch,process.versions.modules].join('-')"], text=True).strip()
            (managed / "managed-checks.json").write_text(
                json.dumps({"runtime": runtime, "review": None, "playwright": None}))
            trace = root / "node-trace.txt"
            preload = root / "trace-node.cjs"
            preload.write_text(
                f"require('node:fs').appendFileSync({json.dumps(str(trace))}, "
                "JSON.stringify([process.execPath, ...process.argv.slice(1)]) + '\\n');")
            script = Path(__file__).resolve().parents[1] / "scripts" / "checks.ps1"
            result = subprocess.run(["powershell", "-NoProfile", "-File", str(script),
                                     "-EnvironmentRoot", str(environment), str(npm), "--version"],
                                    cwd=tree, env={**os.environ, "NODE_OPTIONS": f"--require {json.dumps(str(preload))}",
                                                   "PATH": str(decoy) + os.pathsep + os.environ["PATH"]},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertRegex(result.stdout.strip(), r"^\d+\.\d+\.\d+")
            # Two launches: the probe, then npm's CLI directly. The npm.cmd shim would add another.
            probe, launch = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            cli = node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            self.assertEqual([Path(part) for part in probe], [node])
            self.assertEqual([Path(part) for part in launch[:2]], [node, cli])
            self.assertEqual(launch[2:], ["--version"])
            self.assertFalse((tree / "node_modules").exists())


class ServerPriorityTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows process scheduling")
    def test_background_child_becomes_normal_without_changing_parent(self):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.GetPriorityClass.argtypes = [wintypes.HANDLE]
        kernel.GetPriorityClass.restype = wintypes.DWORD
        original = kernel.GetPriorityClass(kernel.GetCurrentProcess())
        script = """
import ctypes
from ctypes import wintypes
from phalanx.priority import foreground_priority
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.GetCurrentProcess.restype = wintypes.HANDLE
kernel.GetPriorityClass.argtypes = [wintypes.HANDLE]
kernel.GetPriorityClass.restype = wintypes.DWORD
assert kernel.GetPriorityClass(kernel.GetCurrentProcess()) == 0x4000
foreground_priority()
assert kernel.GetPriorityClass(kernel.GetCurrentProcess()) == 0x20
"""
        result = subprocess.run(
            [sys.executable, "-c", script], creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS,
            capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kernel.GetPriorityClass(kernel.GetCurrentProcess()), original)


if __name__ == "__main__":
    unittest.main()
