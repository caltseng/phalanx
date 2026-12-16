"""Bounded newline-delimited JSON-RPC over local Codex app-server stdio."""

import json
from queue import Empty, Queue
import re
import shutil
import subprocess
import tempfile
import threading
import time


class RequestError(LookupError):
    """The app-server rejected a request."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


class AppServer:
    def __init__(self, command, timeout, *, proxy=False, experimental=False):
        if command is None:
            executable = shutil.which("codex")
            if not executable:
                raise FileNotFoundError("Codex CLI not found on PATH; set codex_app_server in the shift config")
            command = [executable, "app-server", *(["proxy"] if proxy else [])]
        self.proxy = proxy
        self.experimental = experimental
        # Keep launch diagnostics local and out of quota and usage snapshots.
        self.stderr = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") if proxy else None
        try:
            self.process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.stderr if proxy else subprocess.DEVNULL,
                                            text=True, encoding="utf-8")
        except OSError as error:
            if self.stderr is not None:
                self.stderr.close()
            raise OSError(f"Cannot start codex app-server: {error.strerror or error}") from error
        self.lines = Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.deadline = time.monotonic() + timeout
        self.next_id = 0

    def _read(self):
        try:
            for line in self.process.stdout:
                self.lines.put(line)
        finally:
            self.lines.put(None)

    def __enter__(self):
        try:
            params = {"clientInfo": {
                "name": "phalanx", "title": "Phalanx", "version": "1",
            }}
            if self.experimental:
                params["capabilities"] = {"experimentalApi": True}
            self.hello = self.call("initialize", params)
            self._send({"method": "initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def _send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def call(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        message = {"method": method, "id": request_id}
        if params is not None:
            message["params"] = params
        self._send(message)
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Codex app-server did not answer {method} in time")
            try:
                line = self.lines.get(timeout=remaining)
            except Empty:
                raise TimeoutError(f"Codex app-server did not answer {method} in time") from None
            if line is None:
                detail = ""
                if self.stderr is not None:
                    self.stderr.seek(0)
                    detail = self.stderr.read().strip()[-300:]
                raise ConnectionError(f"Codex app-server exited before answering {method}"
                                      + (f": {detail}" if detail else ""))
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            # Server requests aren't replies, even if they reuse the same id.
            if isinstance(reply, dict) and reply.get("id") == request_id and "method" not in reply:
                if "error" in reply:
                    error = reply["error"]
                    text = error.get("message") if isinstance(error, dict) else error
                    code = error.get("code") if isinstance(error, dict) else None
                    raise RequestError(f"Codex {method} failed: {str(text or 'request failed')[:300]}", code=code)
                return reply.get("result")

    def __exit__(self, *_):
        try:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            if self.proxy:
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            else:
                self.process.kill()
            self.process.wait(timeout=10)
        finally:
            self.reader.join(timeout=10)
            if not self.reader.is_alive():
                self.process.stdout.close()
            if self.stderr is not None:
                self.stderr.close()


def codex_read(requests, *, command=None, timeout=30):
    """Read usage or quota without starting or resuming a thread."""
    with AppServer(command, timeout) as server:
        results = [server.call(method, params) for method, params in requests]
    agent = server.hello.get("userAgent") if isinstance(server.hello, dict) else None
    match = re.search(r"/([0-9][^ ]*)", agent) if isinstance(agent, str) else None
    return results, f"codex-cli {match.group(1)}" if match else None
