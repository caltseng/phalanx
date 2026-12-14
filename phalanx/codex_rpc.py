"""Bounded local Codex app-server client for read-only usage and quota requests."""

import json
from queue import Empty, Queue
import re
import shutil
import subprocess
import threading
import time


def _rpc_reader(stream, queue):
    for line in stream:
        queue.put(line)
    queue.put(None)


def codex_read(requests, *, command=None, timeout=30):
    """Read from a local app-server using a bounded stdio JSON-RPC exchange."""
    if command is None:
        executable = shutil.which("codex")
        if not executable:
            raise FileNotFoundError("Codex CLI not found on PATH")
        command = [executable, "app-server"]
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
    except OSError as error:
        raise OSError(f"Cannot start codex app-server: {error.strerror or error}") from error
    lines = Queue()
    reader = threading.Thread(target=_rpc_reader, args=(process.stdout, lines), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout

    def call(message, expected):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        while expected is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("codex app-server did not answer in time")
            try:
                line = lines.get(timeout=remaining)
            except Empty:
                raise TimeoutError("codex app-server did not answer in time") from None
            if line is None:
                raise ConnectionError("codex app-server exited before answering")
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if isinstance(reply, dict) and reply.get("id") == expected:
                if "error" in reply:
                    error = reply["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    raise LookupError(str(message or "request failed")[:300])
                return reply.get("result")

    try:
        hello = call({"method": "initialize", "id": 0,
                      "params": {"clientInfo": {"name": "phalanx", "title": "Phalanx", "version": "1"}}}, 0)
        call({"method": "initialized"}, None)
        results = [call({"method": method, "id": identifier, **({"params": params} if params else {})},
                        identifier) for identifier, (method, params) in enumerate(requests, 1)]
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        process.kill()
        process.wait(timeout=10)
        reader.join(timeout=10)
        if not reader.is_alive():
            process.stdout.close()
    agent = hello.get("userAgent") if isinstance(hello, dict) else None
    match = re.search(r"/([0-9][^ ]*)", agent) if isinstance(agent, str) else None
    return results, f"codex-cli {match.group(1)}" if match else None
