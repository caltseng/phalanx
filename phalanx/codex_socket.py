"""Connect to Codex's user-local Unix control socket on supported hosts."""

import os
import select
import socket


def connect(path, timeout):
    if hasattr(socket, "AF_UNIX"):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(os.fspath(path))
        except BaseException:
            sock.close()
            raise
        return sock
    if os.name != "nt":
        raise OSError("This Python build does not support Unix sockets")
    return _connect_windows(path, timeout)


def _connect_windows(path, timeout):
    # Windows Winsock supports AF_UNIX (1), which Windows CPython doesn't expose.
    import ctypes
    import struct

    address = os.fspath(path).encode("utf-8")
    if len(address) >= 108 or b"\0" in address:
        raise OSError("Use a shorter Codex socket path (107 UTF-8 bytes maximum on Windows)")
    sockaddr = struct.pack("=H108s", 1, address)
    winsock = ctypes.WinDLL("Ws2_32.dll")
    native_connect = winsock.connect
    native_connect.argtypes = [ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int]
    sock = socket.socket(1, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        if native_connect(sock.fileno(), sockaddr, len(sockaddr)) != 0:
            code = winsock.WSAGetLastError()
            if code != 10035:  # WSAEWOULDBLOCK: connect in progress.
                raise ctypes.WinError(code)
            _, writable, failed = select.select([], [sock], [sock], timeout)
            if not writable and not failed:
                raise TimeoutError("Timed out connecting to the Codex Unix socket")
            if code := sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                raise ctypes.WinError(code)
        sock.setblocking(True)
        return sock
    except BaseException:
        sock.close()
        raise
