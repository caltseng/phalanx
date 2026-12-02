"""Explicit, disposable local Compose workflow; standard library only.

Never discovers Phalanx configuration, host tokens or remote Docker contexts.
The state directory is private harness configuration, not API durable storage.
"""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[2]
COMPOSE = Path(__file__).with_name("compose.yaml")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class Harness:
    def __init__(self, state):
        self.state = Path(state).resolve()
        if self.state.is_relative_to(ROOT):
            raise RuntimeError("Harness state/credentials must be outside the checkout")
        self.settings = json.loads((self.state / "harness.json").read_text())
        if not re.fullmatch(r"phalanx-pg05-[a-f0-9]{16}", self.settings["project"]):
            raise RuntimeError("Invalid harness ownership marker")
        self.docker = ["docker", "--host", self.local_host(self.settings["docker_host"])]
        self.tokens = dict(line.split("=", 1) for line in
                           (self.state / "compose.env").read_text().splitlines())
        self.env = {key: value for key, value in os.environ.items()
                    if key.upper() not in self.tokens
                    and not key.upper().startswith(("PHALANX_", "COMPOSE_", "DOCKER_", "PG"))}
        self.env["DOCKER_CONFIG"] = str(self.state / "docker-config")
        self.compose = self.docker + [
            "compose", "--profile", "*", "--project-name", self.settings["project"],
            "--env-file", str(self.state / "compose.env"), "-f", str(COMPOSE)]
        self.url = "http://127.0.0.1:" + str(self.settings["api_port"])
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    @staticmethod
    def local_host(host):
        if host not in {"unix:///var/run/docker.sock", "npipe:////./pipe/docker_engine"}:
            raise RuntimeError("Only the explicit local Docker Engine socket/pipe is permitted")
        return host

    def run(self, args, *, data=None, timeout=600):
        try:
            result = subprocess.run(args, input=data, text=True, capture_output=True,
                                    env=self.env, cwd=ROOT, timeout=timeout)
        except FileNotFoundError as error:
            raise RuntimeError("Docker Engine CLI and Compose v2 are required; nothing was installed") from error
        if result.returncode:
            detail = result.stderr
            for value in self.tokens.values():
                if len(value) >= 32:
                    detail = detail.replace(value, "[redacted]")
            detail = re.sub(r"postgres(?:ql)?://\S+", "[redacted DSN]", detail)
            raise RuntimeError(f"Disposable harness command failed (exit {result.returncode}); "
                               "check local Engine/Compose availability, image access and unused ports: "
                               + detail[-2000:])
        return result.stdout.strip()

    def call(self, *args, **kwargs):
        return self.run(self.compose + list(args), **kwargs)

    def prerequisites(self):
        self.run(self.docker + ["compose", "version"], timeout=30)
        if self.run(self.docker + ["info", "--format", "{{.OSType}}"], timeout=30) != "linux":
            raise RuntimeError("A local Linux Docker Engine is required; no context was changed")

    @staticmethod
    def free_ports(*ports):
        for port in ports:
            if not isinstance(port, int) or not 1 <= port <= 65535:
                raise RuntimeError("Ports must be integers between 1 and 65535")
        if len(set(ports)) != len(ports):
            raise RuntimeError("API and PostgreSQL ports must differ")
        sockets = []
        try:
            for port in ports:
                sock = socket.socket()
                sockets.append(sock)
                if os.name == "nt":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", port))
        except OSError as error:
            raise RuntimeError("A requested loopback port is occupied; no listener was stopped") from error
        finally:
            for sock in sockets:
                sock.close()

    @classmethod
    def create(cls, state, api_port, pg_port, docker_host):
        state = Path(state).resolve()
        if state.is_relative_to(ROOT):
            raise RuntimeError("Choose a new private state directory outside the checkout")
        cls.local_host(docker_host)
        cls.free_ports(api_port, pg_port)
        state.mkdir(mode=0o700, parents=True, exist_ok=False)
        (state / "docker-config").mkdir(mode=0o700)
        settings = {"project": "phalanx-pg05-" + secrets.token_hex(8),
                    "api_port": api_port, "pg_port": pg_port, "docker_host": docker_host}
        values = {name: secrets.token_urlsafe(32) for name in
                  ("ADMIN_PASSWORD", "RUNTIME_PASSWORD", "OWNER_TOKEN", "RUNNER_TOKEN")}
        values.update(API_PORT=str(api_port), PG_PORT=str(pg_port))
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                  text=True, capture_output=True, timeout=30)
        if revision.returncode or not re.fullmatch(r"[a-f0-9]{40}", revision.stdout.strip()):
            raise RuntimeError("Cannot identify the checkout revision; Git is required")
        values["SOURCE_REVISION"] = revision.stdout.strip()
        for name, content in (
                ("harness.json", json.dumps(settings)),
                ("compose.env", "\n".join(f"{key}={value}" for key, value in values.items()) + "\n")):
            path = state / name
            with path.open("x", encoding="utf-8") as file:
                file.write(content)
            path.chmod(0o600)
        return cls(state)

    def sql(self, statement):
        return self.call("exec", "-T", "postgres", "psql", "-X", "-q", "-A", "-t",
                         "-U", "phalanx_admin", "-d", "phalanx",
                         "-v", "ON_ERROR_STOP=1", data=statement, timeout=30)

    def initialize(self):
        self.prerequisites()
        self.call("build", "api", "migrator")
        self.call("up", "-d", "--wait", "postgres")
        self.call("run", "--rm", "migrator", "initialize")
        password = self.tokens["RUNTIME_PASSWORD"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,}", password):
            raise RuntimeError("Invalid generated runtime password")
        self.sql(f"""CREATE ROLE phalanx_runtime LOGIN PASSWORD '{password}';
            REVOKE ALL ON DATABASE phalanx FROM PUBLIC;
            GRANT CONNECT ON DATABASE phalanx TO phalanx_runtime;
            GRANT USAGE ON SCHEMA phalanx TO phalanx_runtime;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA phalanx TO phalanx_runtime;
            REVOKE INSERT, UPDATE, DELETE ON phalanx.schema_migrations FROM phalanx_runtime;
            REVOKE INSERT, UPDATE, DELETE ON phalanx.import_receipt FROM phalanx_runtime;
            REVOKE INSERT, UPDATE, DELETE ON phalanx.retained_execution_affinity, phalanx.retained_dispatch_aging FROM phalanx_runtime;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA phalanx TO phalanx_runtime;
            GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA phalanx TO phalanx_runtime;""")
        self.up()

    def up(self):
        self.prerequisites()
        # Docker owns the final exclusive bind. A bind-only preflight here
        # mistakes our just-closed TCP connections in TIME_WAIT for a listener.
        self.call("up", "-d", "--wait", "postgres")
        self.call("up", "-d", "api")
        self.wait_health()

    def request(self, route, body=None, *, token=True, headers=None, key=None):
        selected = {"Content-Type": "application/json"}
        if token:
            selected["Authorization"] = "Bearer " + self.tokens["OWNER_TOKEN"]
        if key:
            selected["Idempotency-Key"] = key
        selected.update(headers or {})
        request = Request(self.url + route, headers=selected,
                          data=None if body is None else json.dumps(body).encode())
        try:
            response = self.http.open(request, timeout=15)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read()

    def wait_health(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                code, body = self.request("/health", token=False)
                if code == 200 and json.loads(body) == {"status": "ok"}:
                    return
            except (URLError, TimeoutError, ConnectionError):
                pass  # Startup polling only; expiry below is an explicit failure.
            time.sleep(0.25)
        raise RuntimeError("Disposable API failed readiness within 60 seconds; no migration was attempted")

    def smoke(self):
        code, _ = self.request("/v1/repositories", {
            "id": "container-fixture", "remote": "https://example.test/disposable.git"})
        if code not in {200, 201}:
            raise RuntimeError("Authenticated repository intake failed")
        code, body = self.request("/v1/items", {
            "repository_id": "container-fixture", "goal": "Disposable container intake", "target": "report"},
            key="pg05-smoke")
        if code != 201:
            raise RuntimeError("Authenticated item intake failed")
        return json.loads(body)["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "up", "down", "smoke", "destroy"))
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--api-port", type=int, default=18080)
    parser.add_argument("--pg-port", type=int, default=15432)
    parser.add_argument("--docker-host", default=(
        "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"))
    parser.add_argument("--confirm-disposable-volume", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        harness = Harness.create(args.state, args.api_port, args.pg_port, args.docker_host)
        harness.initialize()
    else:
        harness = Harness(args.state)
        if args.command == "up":
            harness.up()
        elif args.command == "smoke":
            print("Authenticated disposable item:", harness.smoke())
        elif args.command == "down":
            harness.call("down")
        elif args.command == "destroy":
            if not args.confirm_disposable_volume:
                parser.error("destroy requires --confirm-disposable-volume; only this harness volume is removed")
            harness.call("down", "--volumes")
    print("Disposable harness operation completed; credentials were not printed")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from None
