import hashlib
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import zipfile


SPEC = importlib.util.spec_from_file_location(
    "server_release", Path(__file__).resolve().parents[1] / "scripts" / "server_release.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ServerReleaseTest(unittest.TestCase):
    def package(self, root, files, *, manifest_files=None):
        package = root / "package.zip"
        manifest = {
            "format": "phalanx-go-server-package-v1", "build": {"os": "windows"},
            "files": manifest_files if manifest_files is not None else {
                name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        }
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for name, data in files.items():
                archive.writestr(name, data)
        return package

    def test_extracts_only_verified_package_bytes(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = self.package(root, {"phalanx-server.exe": b"binary", "assets/index.html": b"scribe"})
            binary, manifest = release.unpack(package, root / "extracted")
            self.assertEqual(binary.read_bytes(), b"binary")
            self.assertEqual((binary.parent / "assets" / "index.html").read_bytes(), b"scribe")
            self.assertEqual(manifest["build"]["os"], "windows")

    def test_rejects_tampered_or_unlisted_files_before_extraction(self):
        for inventory in ({"phalanx-server.exe": "0" * 64}, {}):
            with self.subTest(inventory=inventory), TemporaryDirectory() as temporary:
                root = Path(temporary)
                package = self.package(root, {"phalanx-server.exe": b"changed"}, manifest_files=inventory)
                with self.assertRaisesRegex(ValueError, "checksum|inventory"):
                    release.unpack(package, root / "extracted")
                self.assertFalse((root / "extracted").exists())

    def test_rejects_escaping_and_ambiguous_paths(self):
        for name in ("../escape", "/absolute", "C:/absolute", "assets\\escape", "assets/../escape"):
            with self.subTest(name=name), TemporaryDirectory() as temporary:
                root = Path(temporary)
                package = self.package(root, {name: b"bad"})
                with self.assertRaisesRegex(ValueError, "Invalid package path|inventory"):
                    release.unpack(package, root / "extracted")
