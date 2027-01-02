"""Git execution confined to the caller's checkout, without inherited overrides.

Writers can edit a shared repository's configuration, so `run_git` trusts only system, global and
command-line settings to choose programs and hosts. It overrides hooks and the file monitor, and
refuses repository settings that Git would otherwise act on. It never edits the configuration.
This is a check before each command, not isolation: a change made in between can still take effect.
"""

import os
from pathlib import Path
import re
import subprocess
import tempfile

from .local_checks import kill_tree
from .preview_budget import remaining
from .tool_path import find_tool, tool_environment

GIT_TIMEOUT_SECONDS = 60
# Settings that run a program or choose a host. Keys are (section, variable); any subsection matches.
_UNSAFE = {
    ("include", "path"), ("includeif", "path"),  # Not followed by the check, so refused whole.
    ("url", "insteadof"), ("url", "pushinsteadof"),
    ("core", "sshcommand"), ("core", "gitproxy"), ("core", "askpass"),
    ("core", "alternaterefscommand"), ("core", "virtualfilesystem"),
    ("remote", "uploadpack"), ("remote", "receivepack"), ("remote", "vcs"), ("remote", "proxy"),
    ("remote", "lfsurl"), ("remote", "lfspushurl"), ("remote", "lfsdefault"), ("remote", "lfspushdefault"),
    ("remotes", "origin"),  # A remote group named origin replaces the origin remote in a fetch.
    ("fetch", "bundleuri"), ("gc", "recentobjectshook"), ("hook", "command"), ("tar", "command"),
}
# Sections where most settings matter; only these variables are harmless.
_SAFE_VARIABLES = {
    "credential": {"username", "usehttppath", "interactive"},
    "http": {"postbuffer", "lowspeedlimit", "lowspeedtime", "version", "maxrequests", "minsessions",
             "sslbackend", "extraheader"},
    "lfs": {"repositoryformatversion", "access", "locksverify", "fetchinclude", "fetchexclude",
            "concurrenttransfers"},
}
# Nothing can exist below a file, and only someone who can change this client can replace it.
_NO_HOOKS = Path(__file__).resolve().as_posix()
_verified = set()


def _subcommand(args):
    """Split Git's global options from the subcommand and its arguments."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in ("-c", "--git-dir") else 1
    return args[:index], args[index:]


def _is_unsafe(key, value, *, submodule=False):
    section, _, rest = key.partition(".")
    subsection, _, variable = rest.rpartition(".")
    if (section, variable) in _UNSAFE:
        return True
    if section in _SAFE_VARIABLES:
        # An empty helper only clears the inherited ones.
        return variable not in _SAFE_VARIABLES[section] and not (
            (section, variable, value) == ("credential", "helper", ""))
    if (section, variable) == ("protocol", "allow"):
        return value != "never"
    if (section, variable) in (("remote", "promisor"), ("remote", "partialclonefilter")):
        return submodule or subsection != "origin"
    if key == "extensions.partialclone":
        return submodule or value != "origin"
    # Opening a network path contacts its host. Callers verify the checkout's origin URL, not a submodule's.
    return section not in ("remote", "branch", "submodule") and re.match(r"(:\(optional\))?[\\/]([\\/]|\?\?)", value) is not None


def _config_files(path):
    """Return the exact contents of the repository's configuration files, or None away from a worktree root.

    Includes are refused, so these files hold every repository setting.
    """
    root = Path(path or ".")
    marker = root / ".git"
    try:
        # Git uses the directory itself as the repository when its .git is invalid.
        if os.path.lexists(root / "HEAD"):
            return None
        git_dir = marker
        if not marker.is_dir():
            prefix, _, target = os.fsdecode(marker.read_bytes()).rstrip("\r\n").partition("gitdir: ")
            if prefix or not target:
                return None
            git_dir = marker.parent / target
        common = git_dir
        if (git_dir / "commondir").exists():
            common = git_dir / os.fsdecode((git_dir / "commondir").read_bytes()).rstrip("\r\n")
        worktree = git_dir / "config.worktree"
        return (common / "config").read_bytes(), worktree.read_bytes() if worktree.exists() else b""
    except (OSError, ValueError):
        return None


def _verify_config(path, options, command, *, submodule=False, **execution):
    """Refuse unsafe repository settings. Return Git's own failure when it cannot read them."""
    converts = command[0] in ("status", "diff", "archive") or command[:2] == ("worktree", "add")
    files = None if any(option.startswith("--git-dir") for option in options) else _config_files(path)
    verified = (files, options, converts, submodule)
    if files is None or verified not in _verified:
        failed = _check_settings(path, options, command, converts, submodule, **execution)
        if failed is not None:
            return failed
        # Skip only a repeat of the same bytes, and only if they did not change during the check.
        if files is not None and files == _config_files(path):
            if len(_verified) >= 256:
                _verified.clear()
            _verified.add(verified)
    if command[0] in ("status", "diff") and "--ignore-submodules=all" not in command:
        # Git also runs status inside each populated submodule, under that repository's own configuration.
        found = _execute(path, *options, "rev-parse", "--show-toplevel", **execution)
        if found.returncode:
            return found
        top = Path(os.fsdecode(found.stdout).rstrip("\r\n")).resolve()
        if submodule and top != Path(path).resolve():
            raise execution["error"](f"Refusing to run Git {command[0]}: submodule {path} sets 'core.worktree' to "
                                     f"another directory, {top}")
        index = _execute(path, *options, "ls-files", "--full-name", "--stage", "-z", "--", ":/", **execution)
        if index.returncode:
            return index
        for entry in index.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
            nested = top / entry.partition("\t")[2]
            if entry.startswith("160000 ") and os.path.lexists(nested / ".git"):
                failed = _verify_config(nested, options, command, submodule=True, **execution)
                if failed is not None:
                    return failed
    return None


def _check_settings(path, options, command, converts, submodule, **execution):
    result = _execute(path, *options, "config", "--null", "--list", "--show-scope", "--no-includes", **execution)
    if result.returncode:
        return result
    fields = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    settings = [(scope, *setting.partition("\n")[::2]) for scope, setting in zip(fields[::2], fields[1::2])]
    overridden = {key for scope, key, _ in settings if scope == "command"}
    for scope, key, value in settings:
        if scope not in ("local", "worktree"):
            continue
        is_filter = key.startswith("filter.") and key.endswith((".clean", ".smudge", ".process"))
        # The origin is verified in the shared configuration, so one worktree may not replace it.
        replaces_origin = scope == "worktree" and key == "remote.origin.url"
        if replaces_origin or _is_unsafe(key, value, submodule=submodule) or (is_filter and converts and value and key not in overridden):
            name = re.sub(r"//[^/@]*@", "//***@", key)
            raise execution["error"](
                f"Refusing to run Git {command[0]} in {path}: the repository's {scope} Git configuration sets "
                f"{name!r}, which can run a program or contact another host. Review it, then remove it with "
                f"`git config --{scope} --unset-all`, or move it to your global Git configuration if you trust it")
    return None


def _pin_lfs_remote(path, options, **execution):
    """Return the environment that makes Git LFS use origin, the verified remote, whatever a branch tracks."""
    result = _execute(path, *options, "config", "--null", "--get-regexp", r"^branch\..*\.remote$", **execution)
    settings = (setting.partition("\n") for setting in
                result.stdout.decode("utf-8", errors="surrogateescape").split("\0") if setting)
    keys = sorted({key for key, _, remote in settings if remote != "origin"})
    # Unlike command-line options, these allow any branch name and any number of branches.
    env = {"GIT_CONFIG_COUNT": str(len(keys))}
    for index, key in enumerate(keys):
        env |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": "origin"}
    return env


def run_git(path, *args, check=True, stdin=None, error=RuntimeError,
            allowed_returncodes=None, timeout=None, extra_env=None):
    options, command = _subcommand(args)
    execution = {"error": error, "timeout": timeout, "label": args[0]}
    result = _verify_config(path, options, command, **execution) if command else None
    if result is None:
        if command[:1] == ("fetch",):
            command = ("fetch", "--no-recurse-submodules", *command[1:])
        elif command[:2] == ("worktree", "add"):
            extra_env = {**_pin_lfs_remote(path, options, **execution), **(extra_env or {})}
        if command[:1] == ("fetch",) or command[:2] == ("worktree", "add"):
            # Callers verify origin just before these, so a partial clone may get its missing objects from it.
            extra_env = {"GIT_NO_LAZY_FETCH": "0", **(extra_env or {})}
        result = _execute(path, *options, *command, stdin=stdin, extra_env=extra_env, **execution)
    if (result.returncode < 0 or (check and result.returncode)
            or (allowed_returncodes is not None
                and (result.returncode not in allowed_returncodes or (result.returncode and result.stderr)))):
        detail = (result.stderr.decode("utf-8", errors="replace").strip()
                  or result.stdout.decode("utf-8", errors="replace").strip())
        raise error(f"Git {args[0]} failed in {path} (exit {result.returncode}): {detail}")
    return result


def _execute(path, *args, error, timeout, label, stdin=None, extra_env=None):
    if timeout is None:
        timeout = GIT_TIMEOUT_SECONDS
    timeout = remaining(timeout)
    try:
        # Name the .exe: a .cmd wrapper would reinterpret arguments such as HEAD^{commit}.
        executable = find_tool("git.exe" if os.name == "nt" else "git")
        if executable is None:
            raise FileNotFoundError("git was not found on PATH; relative and writer-writable directories are ignored")
        env = {key: value for key, value in tool_environment().items() if not key.upper().startswith("GIT_")}
        env.update({"GIT_NO_LAZY_FETCH": "1", **(extra_env or {})})
        # Files cannot leave communicate() waiting on a pipe inherited by a Git helper.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as stderr, \
                tempfile.TemporaryFile() as input_file:
            command = [executable, "--no-optional-locks", "--no-pager", "-c", "core.fsmonitor=false",
                       "-c", f"core.hooksPath={_NO_HOOKS}",
                       "-c", "protocol.ext.allow=never", "-c", "log.showSignature=false", *args]
            if stdin is not None:
                input_file.write(stdin.encode())
                input_file.seek(0)
            process = subprocess.Popen(
                command, cwd=path, env=env, stdout=output, stderr=stderr,
                stdin=input_file if stdin is not None else subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
            try:
                timeout = remaining(timeout)
                process.wait(timeout=timeout)
            except BaseException as exc:
                try:
                    kill_tree(process)
                except (OSError, subprocess.SubprocessError) as cleanup:
                    raise error(f"Git {label} cleanup failed in {path} after "
                                f"{type(exc).__name__}: {cleanup}") from cleanup
                if isinstance(exc, subprocess.TimeoutExpired):
                    remaining(timeout)
                    raise error(f"Git {label} timed out after {timeout} seconds in {path}") from exc
                raise
            output.seek(0)
            stderr.seek(0)
            return subprocess.CompletedProcess(
                command, process.returncode,
                output.read(os.fstat(output.fileno()).st_size),
                stderr.read(os.fstat(stderr.fileno()).st_size),
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise error(f"Cannot run Git in {path}: {exc}") from exc


def git_text(path, *args, stdin=None, error=RuntimeError, timeout=None):
    return run_git(path, *args, stdin=stdin, error=error, timeout=timeout).stdout.decode(
        "utf-8", errors="surrogateescape")
