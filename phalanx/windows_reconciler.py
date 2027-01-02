"""Contain a Windows deployment's reconciler subprocesses in the launcher's lifetime."""

import ctypes
from ctypes import wintypes as w
from datetime import UTC, datetime, timedelta
import os
import threading

from .reconciler_status import read_receipt

kernel = ctypes.WinDLL("kernel32", use_last_error=True)


def binding(name, result, *arguments):
    function = getattr(kernel, name)
    function.restype = result
    function.argtypes = arguments
    return function


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", w.DWORD),
        ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
        ("active_process_limit", w.DWORD), ("affinity", ctypes.c_size_t),
        ("priority_class", w.DWORD), ("scheduling_class", w.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
        ("memory_limits_and_peaks", ctypes.c_size_t * 4),
    ]


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
        ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
        ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
        ("name", w.WCHAR * 260),
    ]


close = binding("CloseHandle", w.BOOL, w.HANDLE)
open_process = binding("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
wait = binding("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)


def creation_time(handle):
    get_times = binding("GetProcessTimes", w.BOOL, w.HANDLE, *([ctypes.POINTER(ctypes.c_uint64)] * 4))
    times = [ctypes.c_uint64() for _ in range(4)]
    if not get_times(handle, *(ctypes.byref(value) for value in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return times[0].value


def receipt_process(path):
    """Pin the observed process for the restart wait, excluding a reused PID."""
    try:
        receipt = read_receipt(path)
        started = datetime.fromisoformat(receipt["started_at"])
        handle = open_process(0x101000, False, receipt["pid"])  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if handle:
        try:
            created = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=creation_time(handle) // 10)
            if created <= started:
                result, handle = handle, None
                return result
        finally:
            if handle:
                close(handle)
    return None


def processes():
    snapshot = binding("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        first = binding("Process32FirstW", w.BOOL, w.HANDLE, ctypes.POINTER(ProcessEntry))
        advance = binding("Process32NextW", w.BOOL, w.HANDLE, ctypes.POINTER(ProcessEntry))
        if not first(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        entries = {}
        while True:
            entries[entry.pid] = entry.parent, entry.name.lower()
            if not advance(snapshot, ctypes.byref(entry)):
                return entries
    finally:
        close(snapshot)


def watch_launchers():
    """Watch Python redirectors and the scheduled cmd wrapper using pinned process handles."""
    entries = processes()
    pid = os.getppid()
    handles = []
    try:
        child_started = creation_time(binding("GetCurrentProcess", w.HANDLE)())
        while pid:
            parent, name = entries.get(pid, (0, ""))
            if name and name not in {"cmd.exe", "python.exe", "pythonw.exe", "py.exe"}:
                break
            handle = open_process(0x101000, False, pid)
            if not handle:
                raise OSError(f"Reconciler launcher PID {pid} is unavailable")
            handles.append(handle)
            started = creation_time(handle)
            if started > child_started or wait(handle, 0) != 258:
                raise OSError(f"Reconciler launcher PID {pid} already exited")
            child_started = started
            if name == "cmd.exe":
                break
            pid = parent
    except BaseException:
        for handle in handles:
            close(handle)
        raise

    def watch():
        pause = threading.Event()
        while not pause.wait(0.1):
            if any(wait(handle, 0) != 258 for handle in handles):
                # Closing the launcher's job handle also stops every worker and check.
                os._exit(0)

    if handles:
        threading.Thread(target=watch, name="reconciler-launcher-watch", daemon=True).start()


def contain_reconciler():
    """Join a kill-on-close job before starting children so none can escape at launch."""
    create = binding("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
    configure = binding("SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
    assign = binding("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    current = binding("GetCurrentProcess", w.HANDLE)
    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not assign(job, current()):
        error = ctypes.WinError(ctypes.get_last_error())
        close(job)
        raise error
    # Keep the non-inheritable handle open until process exit. Closing it here
    # would also kill this launcher before it could return the worker's exit code.
    watch_launchers()
