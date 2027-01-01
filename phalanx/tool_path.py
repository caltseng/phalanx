"""The PATH this host gives newly opened programs, so tools installed after this process started are found."""

import os


def _installed_path():
    """Return the PATH directories Windows gives newly opened programs; empty elsewhere."""
    if os.name != "nt":
        return []
    import winreg

    directories = []
    for root, name in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                       (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, name) as key:
                value = winreg.QueryValueEx(key, "Path")[0]
        except OSError:
            continue  # That scope defines no PATH.
        directories += winreg.ExpandEnvironmentStrings(value).split(os.pathsep)
    return directories


def refreshed_path():
    """Return this process's PATH followed by any newly installed directories it lacks."""
    path = os.environ.get("PATH", "")
    known = {os.path.normcase(os.path.normpath(entry)) for entry in path.split(os.pathsep) if entry}
    added = []
    for entry in _installed_path():
        directory = os.path.normcase(os.path.normpath(entry)) if entry else ""
        if directory and directory not in known:
            known.add(directory)
            added.append(entry)
    return os.pathsep.join([*([path] if path else []), *added])
