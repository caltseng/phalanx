"""Exclusive handles that fence a quarantined checkout through verification and removal.

Windows share modes are mandatory: an open with no sharing fails while any other process holds a
data, execute or delete handle to the same file or directory, and later opens fail until the
handle closes. POSIX advisory locks cannot exclude restores or external clients, so other hosts
fail closed.
"""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path


SUPPORTED = os.name == "nt"
MISSING_CAPABILITY = ("Host lacks mandatory exclusive file opens: exact-path exclusion of restores and "
                      "external clients through removal needs Windows share-mode handles")
MAX_ENTRIES = 200_000
MAX_VERIFY_BYTES = 256 * 1024 * 1024

# Attributes that carry no data outside the default stream. Anything else (read-only, system,
# sparse, offline or cloud placeholders, encryption, reparse points) is preserved for an operator.
_DIRECTORY = 0x10
_REPARSE = 0x400
_ALLOWED_ATTRIBUTES = 0x2 | _DIRECTORY | 0x20 | 0x80 | 0x800 | 0x2000


class FenceError(OSError):
    """The tree could not be held exclusively or carries data Git cannot restore."""


class DeleteIncomplete(FenceError):
    """Some verified entries may already be gone; the remainder must be reconciled."""


def blob_matches(data, oid, algorithm):
    """True when the bytes are the index blob, or exactly its CRLF checkout form."""
    def digest(content):
        return hashlib.new(algorithm, b"blob %d\0" % len(content) + content).hexdigest()

    if digest(data) == oid:
        return True
    stripped = data.replace(b"\r\n", b"\n")
    return (b"\r" not in stripped and stripped.replace(b"\n", b"\r\n") == data
            and digest(stripped) == oid)


if SUPPORTED:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                       wintypes.DWORD]
    _kernel32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                     wintypes.DWORD]
    _kernel32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    _ntdll.NtQueryInformationFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.LPVOID,
                                              wintypes.ULONG, ctypes.c_int]
    _ntdll.NtQueryInformationFile.restype = ctypes.c_long
    _INVALID = wintypes.HANDLE(-1).value

    class _Info(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                    ("accessed", wintypes.FILETIME), ("written", wintypes.FILETIME),
                    ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
                    ("links", wintypes.DWORD), ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

    class _IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


def _extended(path):
    text = str(Path(path))
    return text if text.startswith("\\\\?\\") else "\\\\?\\" + text


def _error(message):
    code = ctypes.get_last_error()
    if code == 32:
        return FenceError("Fenced worktree is in use by another process")
    return FenceError(f"{message} (Windows error {code})")


class _Entry:
    __slots__ = ("name", "directory", "handle", "attributes", "links", "size")

    def __init__(self, name, handle):
        self.name, self.handle = name, handle


class HeldTree:
    """Every entry under one directory, each opened with no sharing."""

    def __init__(self, root):
        self.root = Path(root)
        self.entries = []

    def _open(self, name):
        handle = _kernel32.CreateFileW(
            _extended(self.root / name) if name else _extended(self.root),
            0x80000000 | 0x10000, 0, None, 3, 0x02000000 | 0x00200000, None)  # read and delete, no sharing
        if handle == _INVALID or handle is None:
            raise _error(f"Cannot hold {name or 'fence root'} exclusively")
        entry = _Entry(name, handle)
        self.entries.append(entry)
        info = _Info()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise _error("Cannot read held entry information")
        entry.attributes, entry.links = info.attributes, info.links
        entry.directory = bool(info.attributes & _DIRECTORY)
        entry.size = info.size_high << 32 | info.size_low
        if info.attributes & _REPARSE:
            raise FenceError("Fenced worktree contains a redirect")
        if len(self.entries) > MAX_ENTRIES:
            raise FenceError("Fenced worktree has too many entries to verify")
        return entry

    def _children(self, entry):
        names, size, kind = [], 64 * 1024, 15  # FileFullDirectoryRestartInfo, then FileFullDirectoryInfo
        buffer = ctypes.create_string_buffer(size)
        while True:
            if not _kernel32.GetFileInformationByHandleEx(entry.handle, kind, buffer, size):
                if ctypes.get_last_error() == 18:  # no more files
                    return names
                raise _error("Cannot list a held directory")
            kind, offset = 14, 0
            while True:
                following = int.from_bytes(buffer.raw[offset:offset + 4], "little")
                length = int.from_bytes(buffer.raw[offset + 60:offset + 64], "little")
                name = buffer.raw[offset + 68:offset + 68 + length].decode("utf-16-le", "surrogatepass")
                if name not in {".", ".."}:
                    names.append(name)
                if not following:
                    break
                offset += following

    def _listing(self, entry):
        return sorted(f"{entry.name}/{name}" if entry.name else name for name in self._children(entry))

    def acquire(self):
        pending = [self._open("")]
        while pending:
            for name in self._listing(pending.pop()):
                child = self._open(name)
                if child.directory:
                    pending.append(child)

    def recheck(self):
        """Fail if an entry appeared after acquisition; held entries cannot be opened by others."""
        held = {entry.name for entry in self.entries}
        for entry in self.entries:
            if entry.directory and not set(self._listing(entry)) <= held:
                raise FenceError("An entry appeared in the fenced worktree after it was held")

    def verify_plain(self):
        """Reject data Git cannot restore: alternate streams, extended attributes, links, attributes."""
        for entry in self.entries:
            if entry.attributes & ~_ALLOWED_ATTRIBUTES:
                raise FenceError("Fenced entry has attributes Git cannot restore")
            if not entry.directory and entry.links != 1:
                raise FenceError("Fenced file has additional hard links")
            if self._streams(entry) != ([] if entry.directory else ["::$DATA"]):
                raise FenceError("Fenced entry has NTFS alternate data streams")
            status, ea = _IoStatus(), wintypes.ULONG()
            if _ntdll.NtQueryInformationFile(entry.handle, ctypes.byref(status), ctypes.byref(ea),
                                             ctypes.sizeof(ea), 7) or ea.value:  # FileEaInformation
                raise FenceError("Fenced entry has extended attributes or they could not be read")

    def _streams(self, entry):
        size = 4096
        while True:
            buffer = ctypes.create_string_buffer(size)
            if _kernel32.GetFileInformationByHandleEx(entry.handle, 7, buffer, size):  # FileStreamInfo
                break
            code = ctypes.get_last_error()
            if code == 38:  # no streams, as for a directory without alternate streams
                return []
            if code != 234 or size >= 1024 * 1024:
                raise _error("Cannot list NTFS streams")
            size *= 4
        names, offset = [], 0
        while True:
            following = int.from_bytes(buffer.raw[offset:offset + 4], "little")
            length = int.from_bytes(buffer.raw[offset + 4:offset + 8], "little")
            names.append(buffer.raw[offset + 24:offset + 24 + length].decode("utf-16-le", "surrogatepass"))
            if not following:
                return names
            offset += following

    def read(self, entry):
        if entry.size > MAX_VERIFY_BYTES:
            raise FenceError("Fenced file is too large to verify")
        if not _kernel32.SetFilePointerEx(entry.handle, 0, None, 0):
            raise _error("Cannot read a held file")
        chunks, total, buffer, count = [], 0, ctypes.create_string_buffer(1024 * 1024), wintypes.DWORD()
        while True:
            if not _kernel32.ReadFile(entry.handle, buffer, len(buffer), ctypes.byref(count), None):
                raise _error("Cannot read a held file")
            if not count.value:
                break
            total += count.value
            if total > MAX_VERIFY_BYTES:
                raise FenceError("Fenced file is too large to verify")
            chunks.append(buffer.raw[:count.value])
        return b"".join(chunks)

    def _final(self, entry):
        """With delete pending (new opens fail), prove no other process holds the entry open and it
        gained no stream or extended attribute; metadata-only opens bypass share modes."""
        status, buffer = _IoStatus(), ctypes.create_string_buffer(4096)
        if _ntdll.NtQueryInformationFile(entry.handle, ctypes.byref(status), buffer, len(buffer), 47):
            return False  # FileProcessIdsUsingFileInformation
        count, width = int.from_bytes(buffer.raw[:4], "little"), ctypes.sizeof(ctypes.c_void_p)
        start = 8 if width == 8 else 4
        others = {int.from_bytes(buffer.raw[start + index * width:start + (index + 1) * width], "little")
                  for index in range(count)} - {os.getpid()}
        ea = wintypes.ULONG()
        return (not others and self._streams(entry) == ([] if entry.directory else ["::$DATA"])
                and not _ntdll.NtQueryInformationFile(entry.handle, ctypes.byref(status), ctypes.byref(ea),
                                                      ctypes.sizeof(ea), 7) and not ea.value)

    def delete(self):
        """Delete through the held handles: files, then directories deepest first."""
        def depth(entry):
            return entry.name.count("/") + 1 if entry.name else 0

        order = ([entry for entry in self.entries if not entry.directory]
                 + sorted((entry for entry in self.entries if entry.directory), key=depth, reverse=True))
        for entry in order:
            label = entry.name or "the fence root"
            flag = ctypes.c_ubyte(1)
            if not _kernel32.SetFileInformationByHandle(entry.handle, 4, ctypes.byref(flag), 1):
                raise DeleteIncomplete(f"Fenced deletion stopped at {label} "
                                       f"(Windows error {ctypes.get_last_error()})")
            try:
                final = self._final(entry)
            except FenceError:
                final = False
            if not final:
                flag = ctypes.c_ubyte(0)
                _kernel32.SetFileInformationByHandle(entry.handle, 4, ctypes.byref(flag), 1)
                raise DeleteIncomplete(f"Fenced deletion stopped at {label}: another process holds it "
                                       "open or it gained data Git cannot restore")
            _kernel32.CloseHandle(entry.handle)
            entry.handle = None

    def close(self):
        for entry in self.entries:
            if entry.handle is not None:
                _kernel32.CloseHandle(entry.handle)
                entry.handle = None


@contextmanager
def hold(root):
    """Hold every entry under root with no sharing until the context exits."""
    if not SUPPORTED:
        raise FenceError(MISSING_CAPABILITY)
    tree = HeldTree(root)
    try:
        tree.acquire()
        yield tree
    finally:
        tree.close()
