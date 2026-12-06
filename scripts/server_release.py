"""Verify a server package and run maintained Go-backed client/admin regressions."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MODULES = ("test_bootstrap.py", "test_deployment.py", "test_go_contract.py", "test_operator_web.py")


def unpack(package, destination):
    with zipfile.ZipFile(package) as archive:
        names = archive.namelist()
        for name in names:
            path = PurePosixPath(name)
            if (not name or path.is_absolute() or ".." in path.parts
                    or "\\" in name or ":" in name or str(path) != name):
                raise ValueError("Invalid package path: " + name)
        if len(set(names)) != len(names):
            raise ValueError("Duplicate package entries")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest["format"] != "phalanx-go-server-package-v1":
            raise ValueError("Unsupported package format")
        if set(names) != set(manifest["files"]) | {"manifest.json"}:
            raise ValueError("Package file inventory differs from manifest")
        for name, digest in manifest["files"].items():
            data = archive.read(name)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Package checksum mismatch: " + name)
        archive.extractall(destination)
    binary = destination / ("phalanx-server.exe" if manifest["build"]["os"] == "windows" else "phalanx-server")
    binary.chmod(0o755)
    return binary, manifest


def rehearse(package, output):
    output = output.resolve()
    if output.is_relative_to(ROOT):
        raise ValueError("Release evidence must be outside the checkout")
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="phalanx-release-") as temporary:
        binary, manifest = unpack(package, Path(temporary))
        env = {key: value for key, value in os.environ.items() if not key.startswith("PHALANX_")}
        identity = json.loads(subprocess.check_output([str(binary), "--version"], env=env, timeout=10))
        if identity != manifest["build"]:
            raise ValueError("Packaged executable identity differs from manifest")
        env["PHALANX_TEST_SERVER"] = str(binary)
        for module in MODULES:
            with (output / (module + ".log")).open("wb") as log:
                subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                                "-p", module, "-v"], cwd=ROOT, env=env,
                               stdout=log, stderr=subprocess.STDOUT, check=True)
    (output / "proof.json").write_text(json.dumps({
        "passed": True, "build": identity,
        "package_sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
        "modules": MODULES,
        "scope": "verified Go package; synthetic current-data restart, backup, roles, replay and Scribe; "
                 "not a live deployment or previous-version rollback certificate",
    }, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rehearse(args.package, args.output)


if __name__ == "__main__":
    main()
