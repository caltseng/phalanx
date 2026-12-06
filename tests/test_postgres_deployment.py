"""Deployment-managed native API launch against an explicitly selected disposable PostgreSQL."""

import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from urllib.error import URLError
from urllib.request import Request, urlopen

from phalanx import deployment
from postgres_fixture import PostgresFixture
from fixtures import WAIT_SECONDS

ROOT = Path(__file__).resolve().parents[1]
OWNER, RUNNER = "o" * 32, "r" * 32


class PostgresDeploymentTest(PostgresFixture, unittest.TestCase):
    def test_deploy_run_serves_postgres_and_fences_a_second_api(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        initialized = subprocess.run(
            [self.admin, "initialize"], env=dict(
                env, PHALANX_STORAGE="postgres", PHALANX_POSTGRES_DSN=self.dsn),
            capture_output=True, timeout=WAIT_SECONDS)
        self.assertEqual(initialized.returncode, 0, "Native disposable PostgreSQL initialize failed")
        package = self.root / "package"
        package.mkdir()
        binary = package / Path(os.environ["PHALANX_TEST_SERVER"]).name
        shutil.copy2(os.environ["PHALANX_TEST_SERVER"], binary)
        shutil.copytree(ROOT / "server" / "assets", package / "assets")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        home = deployment.initialize(self.root / "home", port=port)
        path = home / "deployment.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["server"]["go_binary"] = str(binary)
        path.write_text(json.dumps(config), encoding="utf-8")
        (home / "private.env").write_text(
            f"PHALANX_HOME={home}\nPHALANX_STORAGE=postgres\nPHALANX_POSTGRES_DSN={self.dsn}\n"
            f"PHALANX_OWNER_TOKEN={OWNER}\nPHALANX_RUNNER_TOKEN={RUNNER}\n"
            "PHALANX_GITHUB_TOKEN=example-test-credential\n", encoding="utf-8")
        env.update(PYTHONPATH=str(ROOT), PHALANX_LOCAL_BOARD="0")
        command = [sys.executable, "-m", "phalanx", "deploy", "run", "--config", str(path), "server"]
        check = subprocess.run(
            [sys.executable, "-m", "phalanx", "deploy", "check", "--config", str(path)],
            env=env, capture_output=True, text=True, timeout=WAIT_SECONDS)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertNotIn(self.dsn, check.stdout + check.stderr)
        log_path = self.root / "deploy.log"
        with log_path.open("w+") as log:
            process = subprocess.Popen(
                command, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt")
            try:
                url = f"http://127.0.0.1:{port}"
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
                            self.fail("PostgreSQL deployment did not become healthy:\n" + log.read())
                        time.sleep(0.1)
                request = Request(url + "/v1/muster/status",
                                  headers={"Authorization": "Bearer " + RUNNER})
                with urlopen(request, timeout=WAIT_SECONDS) as response:
                    self.assertEqual(json.load(response)["identity"]["home"], str(home))
                self.assertEqual(self.sql("SELECT count(*) FROM phalanx.work_items"), "0")
                duplicate = subprocess.run(command, env=env, capture_output=True, text=True,
                                           timeout=WAIT_SECONDS)
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertIn("Another API already serves this deployment", duplicate.stderr)
                self.assertNotIn(self.dsn, duplicate.stdout + duplicate.stderr)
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
            self.assertNotIn(self.dsn, log.read())
        self.assertFalse((home / "db").exists())


if __name__ == "__main__":
    unittest.main()
