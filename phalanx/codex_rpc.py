"""Bounded JSON-RPC over Codex's local control socket or explicit JSONL stdio."""

import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import threading
import time

from . import codex_socket
from .tool_path import require_tool, tool_environment


SOCKET_REPAIR = ("Start or restart the configured Codex app-server on its private Unix socket, "
                 "then retry on the next Captain heartbeat")
STDIO_REPAIR = ("Check the configured codex_app_server command and endpoint; it must bridge JSONL stdio. "
                "Use codex_app_server_socket for a WebSocket Unix socket, then retry on the next Captain heartbeat")


def endpoint(config):
    return {"command": config.get("codex_app_server"), "socket_path": config.get("codex_app_server_socket")}


def _default_socket():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "app-server-control" / "app-server-control.sock"


class RequestError(LookupError):
    """The app-server rejected a request."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


class ProtocolMismatch(ConnectionError):
    """The endpoint did not speak the configured Codex launch protocol."""


class AppServer:
    def __init__(self, command, timeout, *, proxy=False, experimental=False, socket_path=None):
        self.deadline = time.monotonic() + timeout
        self.next_id = 0
        self.experimental = experimental
        self.websocket = None
        self.socket_path = (socket_path or _default_socket()) if command is None and (proxy or socket_path) else None
        if self.socket_path is not None:
            return
        if command is None:
            command = ["codex", "app-server"]
        try:
            executable = require_tool(command[0])
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Cannot start codex app-server: {error}; install it or set codex_app_server "
                                    "in the shift config") from None
        self.proxy = proxy
        try:
            self.process = subprocess.Popen([executable, *command[1:]], env=tool_environment(),
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
        except OSError as error:
            raise OSError(f"Cannot start codex app-server: {error.strerror or error}") from error
        self.lines = Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _connect(self):
        try:
            sock = codex_socket.connect(self.socket_path, self._remaining("connect"))
        except OSError as error:
            raise ConnectionError(f"Codex app-server Unix socket is unavailable. {SOCKET_REPAIR}.") from error
        try:
            from websockets.exceptions import WebSocketException
            from websockets.sync.client import unix_connect

            try:
                self.websocket = unix_connect(sock=sock, proxy=None, open_timeout=self._remaining("initialize"),
                                              close_timeout=0.25, compression=None, max_size=32 * 1024 * 1024)
            except (OSError, EOFError, WebSocketException) as error:
                raise ProtocolMismatch("Codex app-server WebSocket handshake failed. Check that the selected endpoint "
                                       f"uses WebSocket over Unix sockets. {SOCKET_REPAIR}.") from error
        except BaseException:
            sock.close()
            raise

    def _read(self):
        try:
            for line in self.process.stdout:
                self.lines.put(line)
        finally:
            self.lines.put(None)

    def __enter__(self):
        try:
            if self.socket_path is not None:
                self._connect()
            params = {"clientInfo": {
                "name": "phalanx", "title": "Phalanx", "version": "1",
            }}
            if self.experimental:
                params["capabilities"] = {"experimentalApi": True}
            self.hello = self.call("initialize", params)
            if not isinstance(self.hello, dict):
                raise ProtocolMismatch("Codex app-server returned an invalid initialize response")
            self._send({"method": "initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def _send(self, message):
        if self.websocket is not None:
            from websockets.exceptions import ConnectionClosed

            try:
                self.websocket.send(json.dumps(message))
            except ConnectionClosed as error:
                raise ConnectionError("Codex app-server WebSocket disconnected") from error
            return
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def _remaining(self, method):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Codex app-server did not answer {method} in time")
        return remaining

    def _receive(self, method):
        remaining = self._remaining(method)
        if self.websocket is not None:
            from websockets.exceptions import ConnectionClosed

            try:
                return self.websocket.recv(timeout=remaining)
            except ConnectionClosed as error:
                raise ConnectionError(f"Codex app-server disconnected before answering {method}") from error
            except TimeoutError:
                raise TimeoutError(f"Codex app-server did not answer {method} in time") from None
        try:
            line = self.lines.get(timeout=remaining)
        except Empty:
            raise TimeoutError(f"Codex app-server did not answer {method} in time") from None
        if line is None:
            repair = f". {STDIO_REPAIR}." if self.proxy else ""
            raise ConnectionError(f"Codex app-server exited before answering {method}{repair}")
        if method == "initialize" and line.startswith("HTTP/"):
            raise ProtocolMismatch(f"Codex app-server returned HTTP on the JSONL transport. {STDIO_REPAIR}.")
        return line

    def call(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        message = {"method": method, "id": request_id}
        if params is not None:
            message["params"] = params
        self._send(message)
        while True:
            line = self._receive(method)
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
        if self.socket_path is not None:
            if self.websocket is not None:
                self.websocket.close()
            return
        try:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            if self.proxy:
                try:
                    self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            else:
                self.process.kill()
            self.process.wait(timeout=1)
        finally:
            self.reader.join(timeout=0.5)
            if not self.reader.is_alive():
                self.process.stdout.close()


def codex_read(requests, *, command=None, timeout=30):
    """Read usage or quota without starting or resuming a thread."""
    with AppServer(command, timeout) as server:
        results = [server.call(method, params) for method, params in requests]
    agent = server.hello.get("userAgent") if isinstance(server.hello, dict) else None
    match = re.search(r"/([0-9][^ ]*)", agent) if isinstance(agent, str) else None
    return results, f"codex-cli {match.group(1)}" if match else None
