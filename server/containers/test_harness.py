import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import Harness, ROOT


class HarnessSafetyTest(unittest.TestCase):
    def test_explicit_private_configuration_never_inherits_host_identity(self):
        with TemporaryDirectory() as temporary, patch.object(Harness, "free_ports"), patch.dict(os.environ, {
                "PHALANX_OWNER_TOKEN": "unrelated-host-token",
                "COMPOSE_PROJECT_NAME": "live-project",
                "DOCKER_HOST": "ssh://remote.invalid", "PGPASSWORD": "host-password"}):
            h = Harness.create(Path(temporary) / "private", 18081, 15433,
                               "unix:///var/run/docker.sock")
            for name in ("PHALANX_OWNER_TOKEN", "COMPOSE_PROJECT_NAME", "DOCKER_HOST", "PGPASSWORD"):
                self.assertNotIn(name, h.env)
            self.assertNotEqual(h.tokens["OWNER_TOKEN"], "unrelated-host-token")
            self.assertNotEqual(h.tokens["OWNER_TOKEN"], h.tokens["RUNNER_TOKEN"])
            self.assertEqual(h.env["DOCKER_CONFIG"], str(h.state / "docker-config"))
            with self.assertRaises(FileExistsError):
                Harness.create(h.state, 18081, 15433, "unix:///var/run/docker.sock")
            secret = h.tokens["ADMIN_PASSWORD"]
            result = subprocess.CompletedProcess([], 1, "", "postgres://admin:" + secret + "@secret.invalid/db failed")
            with patch("subprocess.run", return_value=result):
                with self.assertRaises(RuntimeError) as failure:
                    h.call("up", "-d", "api")
                self.assertNotIn(secret, str(failure.exception))
                self.assertNotIn("secret.invalid", str(failure.exception))
            with patch("subprocess.run", side_effect=FileNotFoundError):
                with self.assertRaisesRegex(RuntimeError, "nothing was installed"):
                    h.prerequisites()

    def test_remote_context_checkout_state_and_occupied_ports_are_refused(self):
        with self.assertRaisesRegex(RuntimeError, "local Docker"):
            Harness.local_host("ssh://remote.invalid")
        with self.assertRaisesRegex(RuntimeError, "outside the checkout"):
            Harness.create(ROOT / "unsafe-credentials", 18081, 15433, "unix:///var/run/docker.sock")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with self.assertRaisesRegex(RuntimeError, "no listener was stopped"):
                Harness.free_ports(listener.getsockname()[1])
            self.assertGreater(listener.fileno(), -1)
