"""Find, and on request close, the one terminal window that shows a process. Windows only.

Run as a separate script, because a process must leave its own console to inspect another one:
`python -I windows_console.py <pid> [--close <allowed pid>...]`. It prints one JSON object.
"""

import ctypes
from ctypes import wintypes
import json
import subprocess
import sys

CONSOLE = "ConsoleWindowClass"
# Windows Terminal gives each of its consoles a hidden window owned by the terminal window that shows it.
PSEUDO = "PseudoConsoleWindow"
TERMINAL = "CASCADIA_HOSTING_WINDOW_CLASS"
GA_ROOTOWNER = 3
WM_CLOSE = 0x0010
# A second opinion on the hidden windows. It can't stand alone: a zoomed pane hides its neighbors from it.
COUNT = (
    "$ErrorActionPreference='Stop'; Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes; "
    "$w=[Windows.Automation.AutomationElement]::FromHandle([IntPtr]{window}); "
    "$a=[Windows.Automation.AutomationElement]; $s=[Windows.Automation.TreeScope]::Descendants; "
    "$t=$w.FindAll($s,(New-Object Windows.Automation.PropertyCondition($a::ControlTypeProperty,"
    "[Windows.Automation.ControlType]::TabItem))).Count; "
    "$p=$w.FindAll($s,(New-Object Windows.Automation.PropertyCondition($a::ClassNameProperty,'TermControl'))).Count; "
    "Write-Output \"$t $p\"")


def _api():
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetConsoleWindow.restype = wintypes.HWND
    kernel.AttachConsole.argtypes = [wintypes.DWORD]
    kernel.GetConsoleProcessList.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    user.GetAncestor.argtypes, user.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    return user, kernel


def _class(user, window):
    name = ctypes.create_unicode_buffer(256)
    user.GetClassNameW(window, name, 256)
    return name.value


def _consoles(user, terminal):
    """Return the hidden console windows of every tab and pane in a terminal window, shown or not."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(window, _):
        if _class(user, window) == PSEUDO and user.GetAncestor(window, GA_ROOTOWNER) == terminal:
            found.append(window)
        return True

    return found if user.EnumWindows(visit, 0) else None


def inspect(user, kernel, pid):
    """Return the window showing that process and every process in its console, or why there is no single one."""
    kernel.FreeConsole()
    if not kernel.AttachConsole(pid):
        return {"reason": "its console could not be inspected"}
    try:
        members = (wintypes.DWORD * 1024)()
        count = kernel.GetConsoleProcessList(members, 1024)
        console = kernel.GetConsoleWindow()
        owner = user.GetAncestor(console, GA_ROOTOWNER) if console else None
    finally:
        kernel.FreeConsole()
    if not 0 < count <= 1024:
        return {"reason": "the processes in its console could not be listed"}
    found = {"console": console, "window": owner,
             "processes": sorted(set(members[:count]) - {kernel.GetCurrentProcessId()})}
    kinds = (_class(user, console) if console else None, _class(user, owner) if owner else None)
    if kinds == (CONSOLE, CONSOLE) and console == owner:
        return found
    if kinds != (PSEUDO, TERMINAL):
        return {**found, "reason": f"it is not shown in a recognized terminal window ({kinds[0]}, {kinds[1]})"}
    if _consoles(user, owner) != [console]:
        return {**found, "reason": "its terminal window has other tabs or panes"}
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                 COUNT.replace("{window}", str(owner))], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        tabs, panes = map(int, result.stdout.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**found, "reason": "the tabs in its terminal window could not be counted"}
    if (tabs, panes) != (1, 1):
        return {**found, "reason": "its terminal window has other tabs or panes"}
    return found


def main(arguments):
    pid = int(arguments[0])
    user, kernel = _api()
    result = inspect(user, kernel, pid)
    if arguments[1:2] == ["--close"] and "reason" not in result:
        others = set(result["processes"]) - set(map(int, arguments[2:]))
        if others or pid not in result["processes"]:
            result["reason"] = "its terminal also runs other programs"
        else:
            result["close_sent"] = bool(user.PostMessageW(result["window"], WM_CLOSE, 0, 0))
    print(json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1:])
