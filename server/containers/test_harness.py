import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
from threading import Thread
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import Harness, ROOT


class HarnessSafetyTest(unittest.TestCase):
    def test_retained_restart_surfaces_engine_port_exclusion_without_takeover(self):
        with TemporaryDirectory() as temporary, patch.object(Harness, "free_ports"):
            h = Harness.create(Path(temporary) / "private", 18081, 15433,
                               "unix:///var/run/docker.sock")
            with patch.object(h, "prerequisites"), patch.object(h, "wait_health") as ready:
                with patch.object(h, "free_ports", side_effect=RuntimeError("TIME_WAIT")):
                    with patch.object(h, "call", return_value=""):
                        h.up()
                    with patch.object(h, "call", side_effect=RuntimeError("engine port occupied")):
                        with self.assertRaisesRegex(RuntimeError, "engine port occupied"):
                            h.up()
                self.assertEqual(ready.call_count, 1)

    def test_loopback_http_never_uses_ambient_proxies_or_follows_redirects(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302 if self.path == "/redirect" else 200)
                self.send_header("Location", "http://redirect.invalid/must-not-follow")
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def log_message(self, *_):
                pass

        with TemporaryDirectory() as temporary, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                with patch.object(Harness, "free_ports"), patch.dict(os.environ, {
                        "HTTP_PROXY": "http://proxy.invalid:9", "NO_PROXY": ""}), patch(
                        "urllib.request.proxy_bypass", return_value=False):
                    h = Harness.create(Path(temporary) / "private", server.server_port, 15433,
                                       "unix:///var/run/docker.sock")
                    self.assertEqual(h.request("/health", token=False), (200, b'{"status":"ok"}'))
                    self.assertEqual(h.request("/redirect", token=False)[0], 302)
            finally:
                server.shutdown()
                worker.join(timeout=5)

    def test_explicit_private_configuration_never_inherits_host_identity(self):
        with TemporaryDirectory() as temporary, patch.object(Harness, "free_ports"), patch.dict(os.environ, {
                "PHALANX_OWNER_TOKEN": "unrelated-host-token",
                "COMPOSE_PROJECT_NAME": "live-project",
                "DOCKER_HOST": "ssh://remote.invalid", "PGPASSWORD": "host-password",
                "ADMIN_PASSWORD": "unrelated-admin", "RUNTIME_PASSWORD": "unrelated-runtime",
                "OWNER_TOKEN": "unrelated-owner", "RUNNER_TOKEN": "unrelated-runner",
                "API_PORT": "18082", "PG_PORT": "15434", "SOURCE_REVISION": "f" * 40}):
            h = Harness.create(Path(temporary) / "private", 18081, 15433,
                               "unix:///var/run/docker.sock")
            for name in ("PHALANX_OWNER_TOKEN", "COMPOSE_PROJECT_NAME", "DOCKER_HOST", "PGPASSWORD"):
                self.assertNotIn(name, h.env)
            for name in h.tokens:
                self.assertNotIn(name, h.env, "Ambient interpolation overrides the explicit private env file")
            self.assertEqual((h.tokens["API_PORT"], h.tokens["PG_PORT"]), ("18081", "15433"))
            self.assertNotEqual(h.tokens["SOURCE_REVISION"], "f" * 40)
            self.assertNotEqual(h.tokens["RUNTIME_PASSWORD"], "unrelated-runtime")
            self.assertNotEqual(h.tokens["OWNER_TOKEN"], "unrelated-owner")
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
