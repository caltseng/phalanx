"""Find host tools: only in directories writers cannot change, and even if installed after this process started."""

from functools import lru_cache
import os
from pathlib import Path
import shutil
import tempfile

# A PATH entry that cannot contain a program: the null device is not a directory.
_NO_TOOLS = os.path.abspath(os.devnull)
_writer_roots = set()  # Real paths, normalized like those from _inspect.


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


def distrust_writer_directories(config):
    """Never run a tool from this shift or reconciler config's worktrees and mapped checkouts."""
    roots = [config.get("worktrees"), *(mapping.get("checkout") for mapping in config["repositories"].values())]
    _writer_roots.update(_normalized(root) for root in roots if root)


def _normalized(path):
    # Path spells a network share root the same way as it does among a directory's parents.
    return os.path.normcase(Path(os.path.realpath(path)))


def _temporary_roots():
    """Shared temp directories, which agent sandboxes commonly let writers change."""
    return {_normalized(root) for root in (tempfile.gettempdir(), *(["/tmp"] if os.name != "nt" else []))}


# Inspecting every PATH directory again for each Git command would be a large part of its run time.
@lru_cache(maxsize=1024)
def _inspect(directory):
    """Return the real directory with its parents, and whether it is in a linked Git worktree, whose .git is a file."""
    real = Path(os.path.realpath(directory))
    lineage = (real, *real.parents)
    return frozenset(map(os.path.normcase, lineage)), any(os.path.isfile(parent / ".git") for parent in lineage)


def _trusted(directory, roots):
    """Linked worktrees are refused by their own marker because a reconciler config doesn't name their root."""
    if not Path(directory).is_absolute():
        return False
    lineage, linked = _inspect(directory)
    return not linked and lineage.isdisjoint(roots)


def trusted_path():
    """Return this process's PATH and any newly installed directories, without relative or writer-writable ones."""
    path = os.environ.get("PATH", "")
    roots = _writer_roots | _temporary_roots()
    known, trusted = set(), []
    for entry in [*path.split(os.pathsep), *_installed_path()]:
        directory = os.path.normcase(os.path.normpath(entry))
        if directory not in known:
            known.add(directory)
            if _trusted(entry, roots):
                trusted.append(entry)
    return os.pathsep.join(trusted)


def find_tool(name):
    """Return the full path of a tool given by bare name or absolute path, or None if no trusted directory has it."""
    if os.path.isabs(name):
        candidates = [name]
    elif os.path.dirname(name):
        return None  # Relative to the current directory.
    else:
        candidates = [os.path.join(entry, name) for entry in trusted_path().split(os.pathsep) if entry]
    roots = _writer_roots | _temporary_roots()
    for candidate in candidates:
        # With a directory in the name, `which` looks only there, never in the current directory.
        found = shutil.which(candidate)
        if found and all(_trusted(os.path.dirname(path), roots) for path in (found, os.path.realpath(found))):
            return found
    return None


def require_tool(name):
    """Return the full path of a tool, or raise an OSError that says which one is missing."""
    found = find_tool(name)
    if found is None:
        raise FileNotFoundError(f"{name!r} was not found on PATH; relative and writer-writable directories are ignored")
    return found


def tool_environment():
    """Return this environment for a host tool, so the helpers it starts follow the same rule."""
    # Shells can search the current directory when PATH is empty or missing, so always name one.
    environment = {**os.environ, "PATH": trusted_path() or _NO_TOOLS}
    if os.name == "nt":
        environment["NODEFAULTCURRENTDIRECTORYINEXEPATH"] = "1"
    return environment
