"""Detect a local Windows Codex app-server whose installation was removed while it kept running.

A desktop app update can move or delete the package a long-running app-server was started from.
The process stays reachable, but it resolves its command host from the original location, so
every native command fails. Anything that can't be established here is reported as unknown.
"""

import os

from .codex_rpc import RequestError


COMMAND_HOST = "codex-code-mode-host.exe"
FEATURES_METHOD = "experimentalFeature/list"


def missing_component(server):
    """Name what the connected app-server's installation lost; "" if intact, None if unknown."""
    peer = peer_process(server)
    if peer is None:
        return None
    image, command_line = peer
    # A relay's process says nothing about the app-server behind it.
    if not os.path.basename(image).lower().startswith("codex"):
        return None
    exists = _exists(image)
    if not exists:
        return None if exists is None else "executable"
    # Codex looks beside its executable and in its package's resource and bin directories.
    directory = os.path.dirname(image)
    package = os.path.dirname(directory)
    found = [_exists(os.path.join(path, COMMAND_HOST)) for path in (
        directory, os.path.join(directory, "codex-resources"),
        os.path.join(package, "codex-resources"), os.path.join(package, "bin"))]
    if any(found):
        return ""
    # An explicit --code-mode-host URL replaces the local host.
    if None in found or command_line is None or "--code-mode-host" in command_line:
        return None
    try:
        reply = server.call(FEATURES_METHOD, {"limit": 1000})
    except (OSError, RequestError):
        return None  # Older servers have neither this method nor a separate command host.
    features = reply.get("data") if isinstance(reply, dict) else None
    required = any(isinstance(feature, dict) and feature.get("name") == "code_mode_host"
                   and feature.get("enabled") is True for feature in features or [])
    return COMMAND_HOST if required else None


def _exists(path):
    try:
        os.stat(path)
        return True
    except (OSError, ValueError) as error:
        # Only "file not found" and "path not found" prove absence; access denial doesn't.
        absent = isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) in (None, 2, 3)
        return False if absent else None


def peer_process(server):
    """Return the original image path and command line of the Unix socket's server, or None."""
    if os.name != "nt" or server.websocket is None:
        return None
    import ctypes
    from ctypes import wintypes

    winsock = ctypes.WinDLL("Ws2_32.dll")
    winsock.WSAIoctl.argtypes = [ctypes.c_size_t, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                                 wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID]
    pid, returned = wintypes.DWORD(), wintypes.DWORD()
    # SIO_AF_UNIX_GETPEERPID
    if winsock.WSAIoctl(server.websocket.socket.fileno(), 0x58000100, None, 0, ctypes.byref(pid), ctypes.sizeof(pid),
                        ctypes.byref(returned), None, None) or not pid.value:
        return None
    return process_image(pid.value)


def process_image(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                  ctypes.POINTER(wintypes.DWORD)]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        image, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        # PROCESS_NAME_NATIVE keeps the path at process creation, as Codex itself does. The
        # Win32 form follows the file when an updater moves it aside.
        if not kernel.QueryFullProcessImageNameW(handle, 1, image, ctypes.byref(size)):
            return None
        return "\\\\?\\GLOBALROOT" + image.value, _command_line(handle)
    finally:
        kernel.CloseHandle(handle)


def _command_line(handle):
    import ctypes
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]

    query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.ULONG, wintypes.LPVOID]
    query.restype = ctypes.c_long
    data = ctypes.create_string_buffer(ctypes.sizeof(UnicodeString) + 65536)
    if query(handle, 60, data, len(data), None) < 0:  # ProcessCommandLineInformation
        return None
    text = UnicodeString.from_buffer(data)
    return ctypes.wstring_at(text.buffer, text.length // 2) if text.buffer else None
