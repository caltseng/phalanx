"""Refresh the managed npm checks shim from a verified base tree, never a writer tree."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory

from .charter import ShiftError
from .file_lock import try_file_lock
from .git import run_git
from .workspaces import WorkspaceError, WorkspaceManager, git


MANIFEST = "package.json"
LOCKFILE = "package-lock.json"
STAMP = "lock.sha256"
REFRESH_LOCK = ".phalanx-refresh.lock"
SHIM = re.compile(r"""&\s+(?:"([^"]+)"|'([^']+)')""")


def _npm_command() -> list[str]:
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    node = shutil.which("node")
    if not npm or not node:
        raise ShiftError("Node.js and npm are required on the Captain's PATH")
    cli = Path(npm).resolve()
    if os.name == "nt":
        cli = cli.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():
        raise ShiftError("Cannot locate npm's JavaScript CLI; check the Captain's npm installation")
    # Older npm can run Git dependency scripts even with --ignore-scripts.
    return [node, "--experimental-permission", "--allow-fs-read=*", "--allow-fs-write=*", str(cli)]


def _installer_environment():
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith("PHALANX_") and key.upper() != "NODE_OPTIONS"}


def _install(command, directory, env, operation):
    try:
        return subprocess.run(command, cwd=directory, env=env, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise ShiftError(f"{operation} timed out after 300 seconds") from exc
    except OSError as exc:
        raise ShiftError(f"Could not start {operation}") from exc


def install_npm(directory: Path) -> None:
    command = _npm_command() + ["ci", "--ignore-scripts", "--include=dev", "--no-audit",
                                "--no-fund", "--prefix=.", "--global=false",
                                "--dry-run=false", "--package-lock-only=false"]
    result = _install(command, directory, _installer_environment(), "npm ci --ignore-scripts")
    if result.returncode:
        # npm output can include private registry or package details.
        code = re.search(rb"(?m)^npm (?:ERR!|error) code ([A-Z][A-Z0-9_]+)\r?$", result.stderr)
        if b"bad option: --experimental-permission" in result.stderr:
            detail = ", Node.js 20+ with permission support is required"
        else:
            detail = f", {code[1].decode('ascii')}" if code else ""
        raise ShiftError(f"npm ci --ignore-scripts failed (exit {result.returncode}{detail})")


def _install_browsers(directory):
    browsers = directory / "ms-playwright"
    browsers.mkdir()
    modules = directory / "node_modules"
    playwright = next((modules / name for name in ("playwright", "playwright-core")
                       if (modules / name).is_dir()), None)
    if playwright is None:
        return
    node = shutil.which("node")
    cli = playwright / "cli.js"
    if not node or not cli.is_file():
        raise ShiftError("Cannot locate Node.js and the installed Playwright CLI")
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS",
    }}
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    result = _install([node, str(cli), "install"], directory, env, "Playwright browser installation")
    if result.returncode:
        raise ShiftError(f"Playwright browser installation failed (exit {result.returncode})")


def _environment_root(mapping):
    # Other checks prefixes are opaque; never interpret them as commands or directories.
    match = SHIM.fullmatch(mapping.get("checks_environment", "").strip())
    if match is None or mapping.get("npm_dependencies") == "local":
        return None
    shim = Path(match[1] or match[2])
    if shim.is_absolute() and shim.name.lower() == "checks.ps1":
        root = shim.parent
        # A checks.ps1 name alone doesn't identify an npm environment.
        if os.path.lexists(root / STAMP) or (root / REFRESH_LOCK).is_file():
            return root
    return None


def _base_inputs(manager, branch):
    try:
        head = manager.resolve_origin_base(branch, fetch=True)
        entries = git(manager.checkout, "--no-replace-objects", "ls-tree", head, "--", MANIFEST, LOCKFILE)
        files = {path: metadata.split() for metadata, path in
                 (line.split("\t", 1) for line in entries.splitlines())}
        if LOCKFILE not in files:
            return None
        if any(files.get(name, [])[:2] not in (["100644", "blob"], ["100755", "blob"])
               for name in (MANIFEST, LOCKFILE)):
            raise ShiftError("The base branch needs tracked, regular package.json and package-lock.json files")
        return tuple(run_git(manager.checkout, "--no-replace-objects", "cat-file", "blob", files[name][2],
                             error=WorkspaceError).stdout for name in (MANIFEST, LOCKFILE))
    except WorkspaceError as exc:
        raise ShiftError("Cannot fetch or read the registered base branch; check origin access and the base mapping") from exc


def _publish(root, staging, digest):
    stamp = root / STAMP
    for name in ("node_modules", "ms-playwright"):
        target = root / name
        if target.is_symlink() or target.is_junction() or (target.exists() and not target.is_dir()):
            raise ShiftError(f"Prepared {name} must be a real directory")
    if stamp.is_symlink():
        raise ShiftError(f"Prepared {STAMP} must be a regular file")
    (staging / STAMP).write_text(digest + "\n", encoding="ascii")
    try:
        # The Windows shim holds the old stamp open while checks run. Retire it
        # before touching shared files; an interrupted publish leaves checks stale.
        if stamp.exists():
            stamp.replace(staging / "previous-stamp")
        for name in ("node_modules", "ms-playwright"):
            target = root / name
            if target.exists():
                target.rename(staging / f"previous-{name}")
            (staging / name).rename(target)
        (staging / STAMP).replace(stamp)
    except OSError as exc:
        raise ShiftError("Cannot publish prepared files; check environment permissions and running local checks") from exc


def _refresh(root, remote, mapping, worktrees):
    checkout = Path(mapping["checkout"])
    if (root.is_relative_to(Path(worktrees).resolve()) or root.is_relative_to(checkout.resolve())
            or checkout.resolve().is_relative_to(root)):
        raise ShiftError("Place the prepared environment outside the checkout and item worktrees")
    manager = WorkspaceManager(checkout, remote, Path(worktrees))
    with try_file_lock(root / REFRESH_LOCK) as locked:
        if not locked:
            return False
        inputs = _base_inputs(manager, mapping["base_branch"])
        if inputs is None:
            return True
        manifest, lock = inputs
        digest = hashlib.sha256(lock.decode("utf-8-sig").replace("\r\n", "\n").encode()).hexdigest()
        try:
            current = (root / STAMP).read_text(encoding="utf-8-sig").strip().lower()
        except FileNotFoundError:
            current = None
        if current == digest:
            return True
        with TemporaryDirectory(prefix="phalanx-refresh-", dir=root) as temporary:
            staging = Path(temporary)
            (staging / MANIFEST).write_bytes(manifest)
            (staging / LOCKFILE).write_bytes(lock)
            install_npm(staging)
            (staging / "node_modules").mkdir(exist_ok=True)
            _install_browsers(staging)
            _publish(root, staging, digest)
    return True


def refresh_prepared_checks(api, config, captain, flags):
    """Keep one non-gating flag per repository and environment, even across Captain handoffs."""
    ready = captain["pickup"]["repositories"]
    mappings = [(repo, mapping, root) for repo, mapping in config["repositories"].items()
                if repo in ready and ready[repo] is None and (root := _environment_root(mapping)) is not None]
    if captain["state"] != "active" or not captain["live"] or not mappings:
        return flags
    registered = {entry["id"]: entry["remote"] for entry in api("/v1/repositories")}
    existing = {flag["kind"]: flag for flag in flags if flag["source"] == "stored"}
    for repo, mapping, root in mappings:
        if repo not in registered:
            continue
        identity = f"{repo}\0{socket.gethostname().casefold()}\0{os.path.normcase(str(root))}"
        key = {"kind": "checks_refresh_failed_" + hashlib.sha256(identity.encode()).hexdigest()[:24]}
        flag = existing.get(key["kind"])
        try:
            checked = _refresh(root.resolve(), registered[repo], mapping, config["worktrees"])
        except (ShiftError, WorkspaceError, OSError, UnicodeError) as exc:
            detail = str(exc) if isinstance(exc, ShiftError) else (
                "Check the prepared environment directory and that its lockfiles are valid UTF-8")
            reason = f"{repo}: prepared checks refresh failed: {detail}"
            if flag is None or flag["reason"] != reason:
                updated = api("/v1/flags", method="PUT", body={
                    **key, "reason": reason, "recovery": "Captain: repair the base or prepared environment; "
                    "the next wake retries automatically. Writers can rely on CI."})
                flags = [entry for entry in flags if entry != flag] + [updated]
        else:
            if checked and flag is not None:
                api("/v1/flags/clear", body=key)
                flags = [entry for entry in flags if entry != flag]
    return flags
