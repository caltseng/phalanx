"""Refresh managed npm checks from verified origin commits, never local worktree files."""

import base64
from dataclasses import dataclass
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import prepared_native
from .charter import ShiftError
from .file_lock import try_file_lock
from .git import run_git
from .json_utils import write_json
from .tool_path import find_tool, tool_environment
from .workspaces import WorkspaceError, WorkspaceManager, git


MANIFEST = "package.json"
LOCKFILE = "package-lock.json"
STAMP = "lock.sha256"
NESTED_PROJECTS = "nested-npm-projects.txt"
NODE_RUNTIME = "node-runtime.txt"
MANAGED_SUFFIX = ".phalanx-npm"
MANAGED_OWNER = ".phalanx-npm-owner"
REVIEWED_CANDIDATE = "reviewed-candidate.json"
CHECKS_METADATA = "managed-checks.json"
REFRESH_LOCK = ".phalanx-refresh.lock"
BROWSER_BASELINE = ".phalanx-playwright-browsers.json"
BROWSER_CACHE = "ms-playwright"
BROWSER_PROVISION_COMMAND = "phx provision-playwright"
CURSOR = ".phalanx-checks-refresh.json"
REFRESH_INSTALL_SECONDS = 180
INSTALL_HOOKS = {"preinstall", "install", "postinstall", "prepublish", "preprepare", "prepare", "postprepare"}
SHIM = re.compile(r"""&\s+(?:"([^"]+)"|'([^']+)')""")
VENDOR_TARBALL = re.compile(r"vendor/(?!(?:aux|con|nul|prn|com[0-9]|lpt[0-9])\.)[a-z0-9][a-z0-9._-]*\.tgz")
PROJECT_COMPONENT = re.compile(r"(?!(?:node_modules|aux|con|nul|prn|com[0-9]|lpt[0-9])$)[a-z0-9][a-z0-9_-]*")
WINDOWS_BROWSER_EXECUTABLES = {
    "chromium": ("chrome-win64/chrome.exe", "chrome-win/chrome.exe"),
    "chromium-headless-shell": ("chrome-headless-shell-win64/chrome-headless-shell.exe",
                                "chrome-win/headless_shell.exe"),
    "firefox": ("firefox/firefox.exe",),
    "webkit": ("Playwright.exe",),
    "ffmpeg": ("ffmpeg-win64.exe",),
    "winldd": ("PrintDeps.exe",),
}


def _node_tool(name, directory):
    return find_tool(str(directory / name) if directory is not None else name)


def _npm_command(directory=None) -> list[str]:
    npm = _node_tool("npm.cmd" if os.name == "nt" else "npm", directory)
    node = _node_tool("node.exe" if os.name == "nt" else "node", directory)
    if not npm or not node:
        raise ShiftError(f"Node.js and npm are required on the Captain's PATH or in {NODE_RUNTIME}; "
                         "relative and writer-writable directories are ignored")
    cli = Path(npm).resolve()
    if os.name == "nt":
        cli = cli.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():
        raise ShiftError("Cannot locate npm's JavaScript CLI; check the Captain's npm installation")
    # Older npm can run Git dependency scripts even with --ignore-scripts.
    try:
        flag = subprocess.check_output(
            [node, "-p", "['--permission','--experimental-permission'].find("
             "flag => process.allowedNodeEnvironmentFlags.has(flag)) || ''"],
            env=_installer_environment(), timeout=10, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ShiftError("Cannot determine the Captain's Node.js permission support") from exc
    if flag not in (b"--permission", b"--experimental-permission"):
        raise ShiftError("Node.js 20+ with permission support is required")
    return [node, flag.decode("ascii"), "--allow-fs-read=*", "--allow-fs-write=*", str(cli)]


def _installer_environment():
    return {key: value for key, value in tool_environment().items()
            if not key.upper().startswith("PHALANX_") and key.upper() != "NODE_OPTIONS"}


def install_npm(directory: Path, *, timeout=300, node_directory=None) -> None:
    command = _npm_command(node_directory) + ["ci", "--ignore-scripts", "--include=dev", "--no-audit",
                                              "--no-fund", "--prefix=.", "--global=false",
                                              "--dry-run=false", "--package-lock-only=false"]
    try:
        result = subprocess.run(command, cwd=directory, env=_installer_environment(),
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ShiftError(f"npm ci --ignore-scripts timed out after {timeout} seconds") from exc
    except OSError as exc:
        raise ShiftError("Could not start npm ci --ignore-scripts") from exc
    if result.returncode:
        # npm output can include private registry or package details.
        code = re.search(rb"(?m)^npm (?:ERR!|error) code ([A-Z][A-Z0-9_]+)\r?$", result.stderr)
        detail = f", {code[1].decode('ascii')}" if code else ""
        raise ShiftError(f"npm ci --ignore-scripts failed (exit {result.returncode}{detail})")


def _lock_packages(lock):
    packages = lock.get("packages")
    if not isinstance(packages, dict) or not all(isinstance(entry, dict) for entry in packages.values()):
        raise ShiftError("Automatic refresh requires an npm lockfile with package install metadata")
    return packages


def _require_no_root_hooks(manifest):
    package = json.loads(manifest)
    if not isinstance(package, dict) or not isinstance(package.get("scripts", {}), dict):
        raise ShiftError("Automatic refresh requires a valid base package.json")
    if INSTALL_HOOKS.intersection(package.get("scripts", {})):
        raise ShiftError("The base manifest has npm install hooks; provision dependencies with approved tooling")


def _node_runtime(directory=None):
    node = _node_tool("node.exe" if os.name == "nt" else "node", directory)
    if not node:
        raise ShiftError("Node.js is required to select a reviewed npm prebuild; "
                         "relative and writer-writable directories are ignored")
    try:
        runtime = subprocess.check_output(
            [node, "-p", "[process.platform,process.arch,process.versions.modules].join('-')"],
            env=_installer_environment(), timeout=10, stderr=subprocess.DEVNULL,
        ).decode("ascii").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ShiftError("Cannot determine the Captain's Node.js platform and ABI") from exc
    if not re.fullmatch(r"[a-z0-9]+-[a-z0-9]+-[0-9]+", runtime):
        raise ShiftError("Invalid Node.js platform or ABI")
    return runtime


class BrowserProvisionRequired(ShiftError):
    def __init__(self, reason):
        super().__init__(f"{reason}; run {BROWSER_PROVISION_COMMAND}")


def _prepared_browsers(root):
    baseline = prepared_native.unlinked(root, BROWSER_BASELINE)
    try:
        recorded = json.loads(baseline.read_text(encoding="utf-8"))
    except FileNotFoundError:
        recorded = None
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BrowserProvisionRequired(f"Invalid {BROWSER_BASELINE}") from exc
    if isinstance(recorded, dict) and isinstance(recorded.get("operator_descriptor"), str):
        return recorded["operator_descriptor"].encode("utf-8")
    if recorded is not None and not isinstance(recorded, str):
        raise BrowserProvisionRequired(f"Invalid {BROWSER_BASELINE}")
    try:
        descriptor = (root / "node_modules" / "playwright-core" / "browsers.json").read_bytes()
    except FileNotFoundError:
        return recorded.encode("utf-8") if recorded is not None else None
    text = descriptor.decode("utf-8")
    if recorded != text:
        write_json(baseline, text)
    return descriptor


def _require_prepared_browsers(root, *projects):
    # Never execute newly installed Playwright code under the Captain account.
    # Reuse the operator-provisioned browser cache only for an identical browser set.
    copies = [path for project in projects for path in (project / "node_modules").rglob("playwright-core")
              if path.parent.name == "node_modules" and path.is_dir()]
    if not copies:
        return None
    cache = prepared_native.unlinked(root, BROWSER_CACHE)
    try:
        prepared = _prepared_browsers(root)
        matched = (prepared is not None and cache.is_dir()
                   and all((path / "browsers.json").read_bytes() == prepared for path in copies))
    except FileNotFoundError:
        matched = False
    if not matched:
        raise BrowserProvisionRequired("Playwright browsers changed or are missing")
    return _inspect_browser_cache(cache, prepared)


def _inspect_browser_cache(cache, prepared):
    try:
        descriptor = json.loads(prepared)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BrowserProvisionRequired("Invalid Playwright browser descriptor") from exc
    if not isinstance(descriptor, dict) or not isinstance(descriptor.get("browsers"), list):
        raise BrowserProvisionRequired("Invalid Playwright browser descriptor")
    installed = []
    browser_available = False
    for browser in descriptor["browsers"]:
        if (not isinstance(browser, dict) or not isinstance(browser.get("name"), str)
                or not isinstance(browser.get("installByDefault"), bool)):
            raise ShiftError("Invalid Playwright browser entry")
        name = browser["name"]
        # Playwright's registry installs this helper by default on Windows, independently of the descriptor flag.
        required = browser["installByDefault"] or name == "winldd"
        if name not in WINDOWS_BROWSER_EXECUTABLES:
            if required:
                raise ShiftError(f"Unrecognized default Playwright browser {name!r}; use CI")
            continue
        overrides = browser.get("revisionOverrides", {})
        if not isinstance(overrides, dict):
            raise ShiftError("Invalid Playwright browser revision overrides")
        revision = overrides.get("win64", browser.get("revision"))
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9]+", revision):
            raise ShiftError("Invalid Playwright browser revision")
        directory = f"{name.replace('-', '_')}-{revision}"
        if not required and not (cache / directory).exists():
            continue
        for exe in WINDOWS_BROWSER_EXECUTABLES[name]:
            relative = f"{directory}/{exe}"
            path = prepared_native.unlinked(cache, relative)
            if path.is_file() and path.stat().st_size:
                installed.append(relative)
                browser_available |= name not in {"ffmpeg", "winldd"}
                break
        else:
            raise BrowserProvisionRequired(f"Playwright browser executable is missing for {directory}")
    if not browser_available and descriptor["browsers"]:
        raise BrowserProvisionRequired("Playwright browser cache has no matching executables")
    return {"descriptor_sha256": hashlib.sha256(prepared).hexdigest(), "installed": sorted(installed)}


def _reject_linked_browser_files(directory, names):
    for name in names:
        path = prepared_native.unlinked(Path(directory), name)
        if not (path.is_dir() or path.is_file()):
            raise ShiftError(f"Prepared browser cache contains a non-regular entry: {name}")
    return ()


def provision_playwright(root: Path, descriptor: Path, source: Path):
    root = root.resolve()
    if not prepared_native.unlinked(root, STAMP).is_file():
        raise ShiftError(f"Use the private prepared environment containing {STAMP}")
    if source.is_symlink() or source.is_junction() or not source.is_dir():
        raise ShiftError("Use an operator-prepared, unlinked Playwright cache directory")
    prepared = descriptor.read_bytes()
    try:
        text = prepared.decode("utf-8")
    except UnicodeError as exc:
        raise BrowserProvisionRequired("Invalid Playwright browser descriptor") from exc
    metadata = _inspect_browser_cache(source, prepared)
    if not metadata["installed"]:
        raise BrowserProvisionRequired("Playwright browser descriptor contains no browsers")
    with try_file_lock(root / REFRESH_LOCK) as locked:
        if not locked:
            raise ShiftError("Prepared checks refresh is busy; retry provisioning when it finishes")
        cache = prepared_native.unlinked(root, BROWSER_CACHE)
        baseline = prepared_native.unlinked(root, BROWSER_BASELINE)
        previous = root / f"{BROWSER_CACHE}.phalanx-previous"
        if os.path.lexists(previous):
            raise ShiftError(f"Inspect the previous cache at {previous} before retrying provisioning")
        if cache.exists() and not cache.is_dir():
            raise ShiftError(f"{BROWSER_CACHE} must be a directory")
        with TemporaryDirectory(prefix="phalanx-browsers-", dir=root) as temporary:
            staging = Path(temporary)
            staged_cache = staging / BROWSER_CACHE
            staged_cache.mkdir()
            directories = {exe.split("/", 1)[0] for exe in metadata["installed"]}
            for name in sorted(directories):
                shutil.copytree(source / name, staged_cache / name, ignore=_reject_linked_browser_files)
            metadata = _inspect_browser_cache(staged_cache, prepared)
            staged_baseline = staging / BROWSER_BASELINE
            write_json(staged_baseline, {"operator_descriptor": text})
            if cache.exists():
                cache.rename(previous)
            try:
                staged_cache.rename(cache)
                try:
                    staged_baseline.replace(baseline)
                except OSError:
                    cache.rename(staged_cache)
                    raise
            except OSError:
                if previous.exists():
                    previous.rename(cache)
                raise
        if previous.exists():
            shutil.rmtree(previous)
    return metadata


def _complete_modules(directory, packages):
    modules = directory / "node_modules"
    if not modules.is_dir() or modules.is_symlink() or modules.is_junction():
        return False
    for location, entry in packages.items():
        parts = location.split("/")
        if parts[0] != "node_modules":
            continue
        if any(part in {"", ".", ".."} or "\\" in part or ":" in part for part in parts):
            raise ShiftError("Invalid package path in the base npm lockfile")
        package = directory.joinpath(*parts)
        if (entry.get("optional") or entry.get("devOptional")) and not package.exists():
            continue
        if not (package / "package.json").is_file():
            return False
        if package.name == "playwright-core" and not (package / "browsers.json").is_file():
            return False
        bins = entry.get("bin", {})
        if isinstance(bins, dict):
            parent = max(i for i, part in enumerate(parts) if part == "node_modules") + 1
            for name in bins:
                if not name or name in {".", ".."} or any(char in name for char in "/\\:"):
                    raise ShiftError("Invalid executable name in the base npm lockfile")
                shim = directory.joinpath(*parts[:parent], ".bin", name)
                if not shim.is_file() or (os.name == "nt" and not shim.with_name(name + ".cmd").is_file()):
                    return False
    return True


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


def _nested_projects(root):
    config = prepared_native.unlinked(root, NESTED_PROJECTS)
    if not config.exists():
        return []
    names = [name for line in config.read_text(encoding="utf-8-sig").split("\n") if (name := line.strip(" \t"))]
    if (len(set(names)) != len(names)
            or any(not all(PROJECT_COMPONENT.fullmatch(part) for part in name.split("/")) for name in names)):
        raise ShiftError(f"{NESTED_PROJECTS} requires unique, lowercase repository-relative npm directories")
    return names


def _node_directory(root):
    config = prepared_native.unlinked(root, NODE_RUNTIME)
    if not config.exists():
        return None
    directory = Path(config.read_text(encoding="utf-8-sig").strip())
    if not directory.is_absolute() or not directory.is_dir():
        raise ShiftError(f"{NODE_RUNTIME} must name an absolute Node.js installation directory")
    return directory


def _tracked_blobs(checkout, head, paths):
    listing = git(checkout, "--no-replace-objects", "ls-tree", "-r", head, "--", *paths)
    entries = {path: metadata.split() for metadata, path in
               (line.split("\t", 1) for line in listing.splitlines())}
    return {
        path: run_git(checkout, "--no-replace-objects", "cat-file", "blob", entries[path][2],
                      # A partial clone may fetch these from origin, which the caller has verified.
                      error=WorkspaceError, extra_env={"GIT_NO_LAZY_FETCH": "0"}).stdout
        for path in paths if entries.get(path, [])[:2] in (["100644", "blob"], ["100755", "blob"])
    }


def _base_inputs(manager, branch, *, reviewed_head=None):
    try:
        head = manager.resolve_origin_base(branch, fetch=True)
        if reviewed_head is not None and head != reviewed_head:
            raise ShiftError("The origin candidate branch no longer matches its reviewed head")
        read_blobs = partial(_tracked_blobs, manager.checkout, head)
        listing = git(manager.checkout, "--no-replace-objects", "ls-tree", head, "--", LOCKFILE)
        if not listing:
            return None
        files = read_blobs((MANIFEST, LOCKFILE))
        if len(files) != 2:
            raise ShiftError("The base branch needs tracked, regular package.json and package-lock.json files")
        return files[MANIFEST], files[LOCKFILE], read_blobs
    except WorkspaceError as exc:
        raise ShiftError("Cannot verify, fetch or read the registered origin branch; "
                         "check origin access and the branch mapping") from exc


def _stage_vendored_tarballs(staging, packages, read_blobs, *, prefix=""):
    expected = {}
    for entry in packages.values():
        source = entry.get("resolved")
        if not isinstance(source, str) or not source.startswith("file:"):
            continue
        path = source.removeprefix("file:")
        integrity = entry.get("integrity")
        if (not VENDOR_TARBALL.fullmatch(path)
                or not isinstance(integrity, str)
                or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity)
                or entry.get("link") or expected.get(path, integrity) != integrity):
            raise ShiftError("Automatic refresh requires local npm dependencies to be SHA-512-pinned lowercase "
                             "vendor/*.tgz files")
        expected[path] = integrity
    if not expected:
        return
    try:
        blobs = read_blobs(tuple(prefix + path for path in expected))
    except WorkspaceError as exc:
        raise ShiftError("Cannot read vendored npm tarballs from the verified origin commit") from exc
    for path, integrity in expected.items():
        data = blobs.get(prefix + path)
        if data is None:
            raise ShiftError("A vendored npm tarball is not a tracked, regular file in the verified origin commit")
        actual = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
        if actual != integrity:
            raise ShiftError("A vendored npm tarball does not match its lockfile integrity")
        destination = staging / path
        destination.parent.mkdir(exist_ok=True)
        with destination.open("xb") as archive:
            archive.write(data)


def _reviewed_commit(root):
    approval = root / REVIEWED_CANDIDATE
    if not os.path.lexists(approval):
        return None
    if approval.is_symlink() or not approval.is_file():
        raise ShiftError(f"{REVIEWED_CANDIDATE} must be a regular file")
    review = json.loads(approval.read_text(encoding="utf-8-sig"))
    if (not isinstance(review, dict) or not isinstance(review.get("branch"), str)
            or not review["branch"] or not isinstance(review.get("head"), str)
            or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", review["head"])):
        raise ShiftError(f"{REVIEWED_CANDIDATE} requires an origin branch and full reviewed commit SHA")
    return {key: review[key] for key in ("branch", "head")}


def _check_managed_owner(root, target):
    marker = root / MANAGED_OWNER
    owner = None
    if os.path.lexists(marker):
        if marker.is_symlink() or not marker.is_file():
            raise ShiftError(f"Prepared {MANAGED_OWNER} must be a regular file")
        owner = marker.read_bytes()
        if not re.fullmatch(rb'"[0-9a-f]{32}"', owner):
            raise ShiftError(f"Prepared {MANAGED_OWNER} is invalid; check the environment ownership marker")
    if os.path.lexists(target):
        sibling = target / MANAGED_OWNER
        if (target.is_symlink() or target.is_junction() or not target.is_dir() or owner is None
                or sibling.is_symlink() or not sibling.is_file() or sibling.read_bytes() != owner):
            raise ShiftError(f"The {MANAGED_SUFFIX} sibling is not owned by this environment; free the reserved path")
    return owner


def _publish(root, target, staging, digest):
    owner = _check_managed_owner(root, target)
    stamp = target / STAMP
    previous = staging.parent / "previous"
    previous_stamp = staging.parent / "previous-stamp"
    if os.path.lexists(stamp) and (stamp.is_symlink() or not stamp.is_file()):
        raise ShiftError(f"Prepared {STAMP} must be a regular file")
    if owner is None:
        # A paired marker binds the directories even when Windows uses an 8.3 path alias.
        marker = root / MANAGED_OWNER
        write_json(marker, uuid4().hex)
        owner = marker.read_bytes()
    (staging / MANAGED_OWNER).write_bytes(owner)
    (staging / STAMP).write_text(digest + "\n", encoding="ascii")
    try:
        # Legacy readers use separate files. Managed readers hold the stamp open
        # while running, so retire it before replacing their dependency directory.
        if stamp.exists():
            stamp.replace(previous_stamp)
        if target.exists():
            target.rename(previous)
        staging.rename(target)
    except OSError as exc:
        if previous.exists():
            previous.rename(target)
        if previous_stamp.exists():
            previous_stamp.replace(stamp)
        raise ShiftError("Cannot publish prepared files; check environment permissions and running local checks") from exc


@dataclass(frozen=True)
class _Project:
    manifest: bytes
    lock: bytes
    digest: str
    packages: dict
    legacy: bool

    @classmethod
    def parse(cls, manifest, lock):
        lock_text = lock.decode("utf-8-sig").replace("\r\n", "\n")
        lock_data = json.loads(lock_text)
        if not isinstance(lock_data, dict):
            raise ShiftError("Automatic refresh requires a valid npm lockfile")
        legacy = lock_data.get("lockfileVersion") == 1 and "packages" not in lock_data
        if legacy:
            dependencies = lock_data.get("dependencies", {})
            if not isinstance(dependencies, dict) or not all(isinstance(entry, dict) for entry in dependencies.values()):
                raise ShiftError("Invalid dependencies in the base npm v1 lockfile")
            packages = {f"node_modules/{name}": entry for name, entry in dependencies.items()}
        else:
            packages = _lock_packages(lock_data)
        return cls(manifest, lock, hashlib.sha256(lock_text.encode()).hexdigest(), packages, legacy)

    def matches(self, directory):
        stamp = prepared_native.unlinked(directory, STAMP)
        return (stamp.is_file() and stamp.read_text(encoding="utf-8-sig").strip().lower() == self.digest
                and _complete_modules(directory, self.packages))


def _install_project(root, staging, project, plan, read_blobs, *, node_directory, prefix=""):
    sqlite_version = plan.get("sqlite")
    binary = prepared_native.sqlite_prebuild(root, sqlite_version) if sqlite_version is not None else None
    staging.mkdir()
    (staging / MANIFEST).write_bytes(project.manifest)
    (staging / LOCKFILE).write_bytes(project.lock)
    _stage_vendored_tarballs(staging, project.packages, read_blobs, prefix=prefix)
    install_npm(staging, timeout=REFRESH_INSTALL_SECONDS, node_directory=node_directory)
    (staging / "node_modules").mkdir(exist_ok=True)
    if not _complete_modules(staging, project.packages):
        raise ShiftError("npm completed but required packages or executables are missing")
    if binary is not None:
        destination = prepared_native.unlinked(
            staging, f"node_modules/better-sqlite3/{prepared_native.SQLITE_MEMBER}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as native:
            native.write(binary)
    if not prepared_native.complete(staging, plan):
        raise ShiftError("npm completed but its reviewed native dependency set is incomplete")


def _refresh_tree(root, target, inputs, *, nested=(), node_directory=None, review=None):
    manifest, lock, read_blobs = inputs
    project = _Project.parse(manifest, lock)
    projects = {"": project}
    for name in nested:
        files = read_blobs((f"{name}/{MANIFEST}", f"{name}/{LOCKFILE}"))
        if len(files) != 2:
            raise ShiftError(f"{name} needs tracked, regular package.json and package-lock.json files")
        projects[name] = _Project.parse(files[f"{name}/{MANIFEST}"], files[f"{name}/{LOCKFILE}"])
    _check_managed_owner(root, target)
    destinations = {name: prepared_native.unlinked(target, f"projects/{name.replace('/', '!')}") for name in nested}
    destinations[""] = target
    stamp = target / STAMP
    matching_managed = (stamp.is_file() and not stamp.is_symlink()
                        and stamp.read_text(encoding="utf-8-sig").strip().lower() == project.digest)
    if not matching_managed and not nested and node_directory is None and review is None and project.matches(root):
        return
    needs_prebuild = any(entry.get("hasInstallScript") for item in projects.values() for entry in item.packages.values())
    runtime = _node_runtime(node_directory) if needs_prebuild or node_directory is not None else None
    plans = {name: prepared_native.recipes(item.packages, runtime) if runtime else {}
             for name, item in projects.items()}
    if matching_managed and all(item.matches(destinations[name]) for name, item in projects.items()):
        try:
            metadata = json.loads(prepared_native.unlinked(target, CHECKS_METADATA).read_text(encoding="utf-8"))
        except FileNotFoundError:
            metadata = None
        if metadata is not None:
            browsers = _require_prepared_browsers(root, *destinations.values())
            if (_matching_metadata(metadata, runtime, review, browsers)
                    and all(prepared_native.complete(destinations[name], plan) for name, plan in plans.items())):
                return
    for item in projects.values():
        if item.legacy:
            raise ShiftError("Automatic refresh requires an npm lockfile with package install metadata")
        _require_no_root_hooks(item.manifest)
    with TemporaryDirectory(prefix="phalanx-refresh-", dir=root.parent) as temporary:
        staging = Path(temporary) / "next"
        _install_project(root, staging, project, plans[""], read_blobs, node_directory=node_directory)
        staged = [staging]
        for name in nested:
            item = projects[name]
            scratch = Path(temporary) / "project"
            try:
                _install_project(root, scratch, item, plans[name], read_blobs,
                                 node_directory=node_directory, prefix=f"{name}/")
            except ShiftError as exc:
                raise ShiftError(f"{name}: {exc}") from exc
            (scratch / STAMP).write_text(item.digest + "\n", encoding="ascii")
            destination = staging / destinations[name].relative_to(target)
            destination.parent.mkdir(exist_ok=True)
            scratch.rename(destination)
            staged.append(destination)
        browsers = _require_prepared_browsers(root, *staged)
        write_json(staging / CHECKS_METADATA, {"runtime": runtime, "review": review, "playwright": browsers})
        _publish(root, target, staging, project.digest)


def _matching_metadata(metadata, runtime, review, browsers):
    if (not isinstance(metadata, dict) or set(metadata) != {"runtime", "review", "playwright"}
            or metadata["runtime"] != runtime or metadata["review"] != review):
        return False
    recorded = metadata["playwright"]
    if browsers is None:
        return recorded is None
    if not isinstance(recorded, dict) or recorded.get("descriptor_sha256") != browsers["descriptor_sha256"]:
        return False
    installed = recorded.get("installed")
    if not isinstance(installed, list) or not all(isinstance(name, str) for name in installed):
        return False
    if not set(installed).issubset(browsers["installed"]):
        raise BrowserProvisionRequired("Playwright browser cache lost installed executables")
    return True


def _refresh(root, remote, mapping, worktrees):
    checkout = Path(mapping["checkout"])
    # Keep the managed trees out of Node's upward search path through legacy node_modules.
    target = root.with_name(root.name + MANAGED_SUFFIX)
    candidate = target.with_name(target.name + "-candidate")
    if any(path.is_relative_to(Path(worktrees).resolve()) or path.is_relative_to(checkout.resolve())
           or checkout.resolve().is_relative_to(path) for path in (root, target, candidate)):
        raise ShiftError("Place the prepared environment outside the checkout and item worktrees")
    manager = WorkspaceManager(checkout, remote, Path(worktrees))
    with try_file_lock(root / REFRESH_LOCK) as locked:
        if not locked:
            return False
        if (root / BROWSER_CACHE).is_dir():
            _prepared_browsers(root)
        nested = _nested_projects(root)
        node_directory = _node_directory(root)
        inputs = _base_inputs(manager, mapping["base_branch"])
        if inputs is not None:
            _refresh_tree(root, target, inputs, nested=nested, node_directory=node_directory)
        elif nested:
            raise ShiftError(f"{NESTED_PROJECTS} requires a root package-lock.json")
        if review := _reviewed_commit(root):
            inputs = _base_inputs(manager, review["branch"], reviewed_head=review["head"])
            if inputs is None:
                raise ShiftError("The reviewed origin candidate has no tracked package-lock.json")
            _refresh_tree(root, candidate, inputs, nested=nested, node_directory=node_directory, review=review)
    return True


def _next_environment(mappings, worktrees):
    state = Path(worktrees) / CURSOR
    state.parent.mkdir(parents=True, exist_ok=True)
    with try_file_lock(state.with_suffix(".lock")) as locked:
        if not locked:
            return None
        previous = json.loads(state.read_text(encoding="utf-8")) if state.exists() else ""
        if not isinstance(previous, str):
            raise ShiftError("Invalid prepared checks rotation cursor")
        ordered = sorted(mappings)
        selected = next((entry for entry in ordered if entry[0] > previous), ordered[0])
        write_json(state, selected[0])
        return selected


def _flag_key(identity):
    return {"kind": "checks_refresh_failed_" + hashlib.sha256(identity.encode()).hexdigest()[:24]}


def _set_failure(api, flags, key, reason, recovery):
    flag = next((entry for entry in flags if entry["kind"] == key["kind"] and entry["source"] == "stored"), None)
    if flag is not None and flag["reason"] == reason and flag.get("recovery") == recovery:
        return flags
    updated = api("/v1/flags", method="PUT", body={**key, "reason": reason, "recovery": recovery})
    return [entry for entry in flags if entry != flag] + [updated]


def _clear_failure(api, flags, key):
    if not any(entry["kind"] == key["kind"] and entry["source"] == "stored" for entry in flags):
        return flags
    api("/v1/flags/clear", body=key)
    return [entry for entry in flags if not (entry["kind"] == key["kind"] and entry["source"] == "stored")]


def refresh_prepared_checks(api, config, captain, flags, remotes):
    """Keep one non-gating flag per repository and environment, even across Captain handoffs."""
    ready = captain["pickup"]["repositories"]
    mappings = [(repo, mapping, root) for repo, mapping in config["repositories"].items()
                if repo in ready and ready[repo] is None and (root := _environment_root(mapping)) is not None]
    if captain["state"] != "active" or not captain["live"] or not mappings:
        return flags
    host = socket.gethostname().casefold()
    worktrees = config["worktrees"]
    cursor_key = _flag_key(f"rotation\0{host}\0{os.path.normcase(worktrees)}")
    try:
        selected = _next_environment(mappings, worktrees)
    except (OSError, UnicodeError, json.JSONDecodeError, ShiftError):
        return _set_failure(api, flags, cursor_key, "Prepared checks refresh cannot update its rotation cursor",
                            f"Captain: check {CURSOR} and worktree root permissions; a later wake retries.")
    if selected is None:
        return flags
    flags = _clear_failure(api, flags, cursor_key)
    repo, mapping, root = selected
    key = _flag_key(f"{repo}\0{host}\0{os.path.normcase(str(root))}")
    remote = remotes.get(repo)
    if remote is None:
        return flags
    try:
        checked = _refresh(root.resolve(), remote, mapping, worktrees)
    except (ShiftError, WorkspaceError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        detail = str(exc) if isinstance(exc, ShiftError) else (
            "Check the environment directory and that the base lockfile is valid npm JSON in UTF-8")
        reason = f"{repo}: prepared checks refresh failed: {detail}"
        recovery = (f"Operator: run {BROWSER_PROVISION_COMMAND} --help and follow docs/npm-provisioning.md."
                    if isinstance(exc, BrowserProvisionRequired)
                    else "Captain: repair the base or prepared environment.")
        return _set_failure(api, flags, key, reason, f"{recovery} "
                            "A later wake retries automatically. Writers can rely on CI.")
    return _clear_failure(api, flags, key) if checked else flags
