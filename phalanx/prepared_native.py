"""Reviewed Windows npm prebuild recipes; never run package lifecycle hooks."""

import hashlib
import io
import os
from pathlib import Path
import re
import tarfile

from .charter import ShiftError


RUNTIME_STAMP = "node-runtime"
SQLITE_ARCHIVE = "better-sqlite3-v12.9.1-node-v115-win32-x64.tar.gz"
SQLITE_ARCHIVE_BYTES = 1037452
SQLITE_ARCHIVE_SHA256 = "e3ef628751e557172adfff1cd55189cae0630dd1aa6421053e3c7b82f64e5e2e"
SQLITE_BINARY_SHA256 = "ff833e12914350ae898bf8c84f41b53687d946f5ce72ade1dc8522b17ea76d74"
SQLITE_MEMBER = "build/Release/better_sqlite3.node"
ESBUILD_VERSION = "0.25.12"
ESBUILD_INTEGRITY = "sha512-bbPBYYrtZbkt6Os6FiTLCTFxvq4tt3JKall1vRwshA3fdVztsLAatFaZobhkBC8/BrPetoa0oksYoKXoG4ryJg=="
ESBUILD_WIN_INTEGRITY = "sha512-alJC0uCZpTFrSL0CCDjcgleBXPnCrEAhTBILpeAp7M/OFgoqtAetfBzX0xM00MUsVVPpVjlPuMbREqnZCXaTnA=="


def _registry_entry(entry, name, version, integrity=None):
    tarball = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
    sri = entry.get("integrity")
    return (entry.get("version") == version and entry.get("resolved") == tarball
            and isinstance(sri, str) and re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", sri)
            and (integrity is None or sri == integrity) and not entry.get("link"))


def recipes(packages, runtime):
    """Only these exact lock entries have reviewed script-free alternatives."""
    plan = set()
    platform, arch, abi = runtime.split("-")
    for location, entry in packages.items():
        if not entry.get("hasInstallScript"):
            continue
        if platform == "win32" and arch == "x64":
            if (location == "node_modules/esbuild"
                    and _registry_entry(entry, "esbuild", ESBUILD_VERSION, ESBUILD_INTEGRITY)
                    and _registry_entry(packages.get("node_modules/@esbuild/win32-x64", {}),
                                        "@esbuild/win32-x64", ESBUILD_VERSION, ESBUILD_WIN_INTEGRITY)):
                plan.add("esbuild")
                continue
            if (abi == "115" and location == "node_modules/better-sqlite3"
                    and _registry_entry(entry, "better-sqlite3", "12.9.1")):
                plan.add("sqlite")
                continue
            if (location == "node_modules/fsevents" and entry.get("optional") is True
                    and entry.get("os") == ["darwin"] and _registry_entry(entry, "fsevents", "2.3.3")):
                plan.add("no-fsevents")
                continue
        raise ShiftError("The base lockfile requires lifecycle scripts without a reviewed prebuild "
                         "for this Node runtime; provision dependencies with approved tooling")
    return plan


def unlinked(root: Path, relative: str) -> Path:
    path = root
    for part in relative.split("/"):
        path /= part
        if path.is_symlink() or path.is_junction():
            raise ShiftError("Prepared dependencies contain a linked path")
    return path


def sqlite_prebuild(root):
    archive = unlinked(root, f"prebuilds/{SQLITE_ARCHIVE}")
    if not archive.is_file():
        raise ShiftError(f"Place the reviewed {SQLITE_ARCHIVE} release asset in the environment's prebuilds directory")
    with archive.open("rb") as source:
        contents = source.read(SQLITE_ARCHIVE_BYTES + 1)
    if hashlib.sha256(contents).hexdigest() != SQLITE_ARCHIVE_SHA256:
        raise ShiftError("better-sqlite3 prebuild archive checksum does not match the reviewed release")
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as tar:
        binary = tar.extractfile(SQLITE_MEMBER)
        if binary is None:
            raise ShiftError("The reviewed better-sqlite3 archive is missing its native binary")
        with binary:
            return binary.read()


def complete(directory, plan):
    if "no-fsevents" in plan and os.path.lexists(directory / "node_modules" / "fsevents"):
        return False
    if "esbuild" in plan:
        # esbuild's JavaScript launcher resolves the platform package directly.
        exe = unlinked(directory, "node_modules/@esbuild/win32-x64/esbuild.exe")
        if not exe.is_file() or exe.stat().st_size == 0:
            return False
    if "sqlite" in plan:
        binary = unlinked(directory, f"node_modules/better-sqlite3/{SQLITE_MEMBER}")
        if not binary.is_file() or hashlib.sha256(binary.read_bytes()).hexdigest() != SQLITE_BINARY_SHA256:
            return False
    return True
