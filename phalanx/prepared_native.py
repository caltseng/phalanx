"""Reviewed Windows npm prebuild recipes; never run package lifecycle hooks."""

import hashlib
import io
import os
from pathlib import Path
import re
import tarfile
from typing import NamedTuple

from .charter import ShiftError


class SqlitePrebuild(NamedTuple):
    archive_bytes: int
    archive_sha256: str
    binary_sha256: str
    integrity: str | None = None


SQLITE_PREBUILDS = {
    "12.9.0": SqlitePrebuild(
        1035935,
        "41f64f24bec4311723299fe287a7627039c12ffe8d180daa4865ae1b5f569a4b",
        "06225cabbcaceb458121bc1d69200c30b29405414df54e87d50ed196f54adc22",
        "sha512-wqUv4Gm3toFpHDQmaKD4QhZm3g1DjUBI0yzS4UBl6lElUmXFYdTQmmEDpAFa5o8FiFiymURypEnfVHzILKaxqQ==",
    ),
    "12.9.1": SqlitePrebuild(
        1037452,
        "e3ef628751e557172adfff1cd55189cae0630dd1aa6421053e3c7b82f64e5e2e",
        "ff833e12914350ae898bf8c84f41b53687d946f5ce72ade1dc8522b17ea76d74",
    ),
}
SQLITE_MEMBER = "build/Release/better_sqlite3.node"
ESBUILD_PINS = {
    "0.25.12": (
        "sha512-bbPBYYrtZbkt6Os6FiTLCTFxvq4tt3JKall1vRwshA3fdVztsLAatFaZobhkBC8/BrPetoa0oksYoKXoG4ryJg==",
        "sha512-alJC0uCZpTFrSL0CCDjcgleBXPnCrEAhTBILpeAp7M/OFgoqtAetfBzX0xM00MUsVVPpVjlPuMbREqnZCXaTnA==",
    ),
    "0.28.2": (
        "sha512-HKVLS8dvII+xoKW9kmqxbRKrnWEXfJJr/FZhhJmiqIB0e053QNYFqOBouTMO/k5sID4MvCiUCvv8b9M4h32wIA==",
        "sha512-5ebpxr3nWMzrL/rnUI755Jkuee0bHL/Gq0WTF9lvcpv73wAp5eu8MfBUgWK9bhWvZjj7yX8etf/8tI8Ney695g==",
    ),
}


def _registry_entry(entry, name, version, integrity=None):
    tarball = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
    sri = entry.get("integrity")
    return (entry.get("version") == version and entry.get("resolved") == tarball
            and isinstance(sri, str) and re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", sri)
            and (integrity is None or sri == integrity) and not entry.get("link"))


def recipes(packages, runtime):
    """Only these exact lock entries have reviewed script-free alternatives."""
    plan: dict[str, str | None] = {}
    platform, arch, abi = runtime.split("-")
    for location, entry in packages.items():
        if not entry.get("hasInstallScript"):
            continue
        if platform == "win32" and arch == "x64":
            version = entry.get("version")
            if location == "node_modules/esbuild" and isinstance(version, str) and version in ESBUILD_PINS:
                integrity, binary = ESBUILD_PINS[version]
                if (_registry_entry(entry, "esbuild", version, integrity)
                        and _registry_entry(packages.get("node_modules/@esbuild/win32-x64", {}),
                                            "@esbuild/win32-x64", version, binary)):
                    plan["esbuild"] = None
                    continue
            if abi == "115" and location == "node_modules/better-sqlite3":
                prebuild = SQLITE_PREBUILDS.get(version) if isinstance(version, str) else None
                if prebuild is not None and _registry_entry(entry, "better-sqlite3", version, prebuild.integrity):
                    plan["sqlite"] = version
                    continue
            if (location == "node_modules/fsevents" and entry.get("optional") is True
                    and entry.get("os") == ["darwin"] and _registry_entry(entry, "fsevents", "2.3.3")):
                plan["no-fsevents"] = None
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


def sqlite_prebuild(root, version):
    recipe = SQLITE_PREBUILDS[version]
    name = f"better-sqlite3-v{version}-node-v115-win32-x64.tar.gz"
    archive = unlinked(root, f"prebuilds/{name}")
    if not archive.is_file():
        raise ShiftError(f"Place the reviewed {name} release asset in the environment's prebuilds directory")
    with archive.open("rb") as source:
        contents = source.read(recipe.archive_bytes + 1)
    if hashlib.sha256(contents).hexdigest() != recipe.archive_sha256:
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
    if (version := plan.get("sqlite")) is not None:
        binary = unlinked(directory, f"node_modules/better-sqlite3/{SQLITE_MEMBER}")
        if not binary.is_file() or hashlib.sha256(binary.read_bytes()).hexdigest() != SQLITE_PREBUILDS[version].binary_sha256:
            return False
    return True
