"""Loopback-only wire fault owned by PostgreSQL acceptance tests."""

import socket
import socketserver
import struct
import threading

from fixtures import WAIT_SECONDS


def receive(stream, count):
    parts = bytearray()
    while len(parts) < count:
        part = stream.recv(count - len(parts))
        if not part:
            return None
        parts.extend(part)
    return bytes(parts)


class CommitAckProxy:
    """Drop exactly one real receipt transaction's COMMIT acknowledgement."""

    def __init__(self, port):
        self.armed = threading.Event()
        self.committed = threading.Event()
        self.hold = threading.Event()
        self.release = threading.Event()
        self.closing = threading.Event()
        self.expected_disconnects = threading.Event()
        self.dropped = threading.Event()
        self.target = None
        self.connections = set()
        self.lock = threading.Lock()
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                upstream = socket.create_connection(("127.0.0.1", port), timeout=10)
                upstream.settimeout(None)
                with proxy.lock:
                    if proxy.closing.is_set():
                        upstream.close()
                        return
                    proxy.connections.update((self.request, upstream))
                stop = threading.Event()
                receipt = threading.Event()

                def close():
                    stop.set()
                    for stream in (self.request, upstream):
                        try:
                            stream.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass  # The injected disconnect may already have closed this endpoint.

                def frontend():
                    try:
                        header = receive(self.request, 4)
                        if header is None:
                            return
                        body = receive(self.request, struct.unpack("!I", header)[0] - 4)
                        if body is None:
                            return
                        upstream.sendall(header + body)
                        while not stop.is_set():
                            header = receive(self.request, 5)
                            if header is None:
                                return
                            body = receive(self.request, struct.unpack("!I", header[1:])[0] - 4)
                            if body is None:
                                return
                            if proxy.armed.is_set() and (
                                    b"INSERT INTO request_receipts" in body or
                                    proxy.target is not None and proxy.target in body):
                                receipt.set()
                            upstream.sendall(header + body)
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as error:
                        proxy.disconnects.append({"direction": "frontend", "kind": type(error).__name__})
                    except OSError:
                        if not stop.is_set() and not proxy.closing.is_set() and not proxy.expected_disconnects.is_set() and not (
                                receipt.is_set() and proxy.committed.is_set()):
                            proxy.errors.append("Unexpected frontend disconnect")
                    finally:
                        close()

                forward = threading.Thread(target=frontend)
                forward.start()
                try:
                    while not stop.is_set():
                        header = receive(upstream, 5)
                        if header is None:
                            break
                        body = receive(upstream, struct.unpack("!I", header[1:])[0] - 4)
                        if body is None:
                            break
                        if header[:1] == b"C" and body == b"COMMIT\0" and receipt.is_set():
                            with proxy.lock:
                                if proxy.armed.is_set():
                                    proxy.armed.clear()
                                    intercepted = True
                                else:
                                    intercepted = False
                            if intercepted:
                                proxy.committed.set()
                                if proxy.hold.is_set() and not proxy.release.wait(timeout=WAIT_SECONDS):
                                    proxy.errors.append("COMMIT barrier was not released")
                                proxy.dropped.set()
                                break
                        self.request.sendall(header + body)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as error:
                    proxy.disconnects.append({"direction": "backend", "kind": type(error).__name__})
                except OSError:
                    if not stop.is_set() and not proxy.closing.is_set() and not proxy.expected_disconnects.is_set():
                        proxy.errors.append("Unexpected backend disconnect")
                finally:
                    close()
                    forward.join(timeout=10)
                    if forward.is_alive():
                        proxy.errors.append("Proxy frontend did not drain")
                    with proxy.lock:
                        proxy.connections.difference_update((self.request, upstream))
                    upstream.close()

        self.errors = []
        self.disconnects = []
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.block_on_close = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def close(self):
        self.closing.set()
        self.release.set()
        self.server.shutdown()
        with self.lock:
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.server.server_close()
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("Owned COMMIT proxy did not stop")
        if self.errors:
            raise RuntimeError("; ".join(self.errors))
