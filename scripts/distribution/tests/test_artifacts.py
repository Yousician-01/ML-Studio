"""Security regressions for the build-time artifact boundary (stdlib only)."""

import base64
import hashlib
import importlib.util
import json
import os
import stat
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "artifacts.py"


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE.exists(), "artifact verifier is required")
        spec = importlib.util.spec_from_file_location("artifacts", MODULE)
        self.a = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.a)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def fixture(self):
        root = self.base / "input"
        root.mkdir()
        (root / "z.txt").write_text("hello", encoding="utf-8")
        (root / "bin").mkdir()
        (root / "bin/run").write_bytes(b"#!/bin/sh\n")
        (root / "bin/run").chmod(0o755)
        return root

    def test_deterministic_archive_and_fresh_extraction(self):
        root = self.fixture()
        one, two = self.base / "one.zip", self.base / "two.zip"
        self.a.create_archive(root, one)
        os.utime(root / "z.txt", (1000000000, 1000000000))
        self.a.create_archive(root, two)
        self.assertEqual(one.read_bytes(), two.read_bytes())
        self.assertEqual(self.a.verify_archive(one), self.a.inventory(root))
        output = self.base / "output"
        self.a.extract_archive(one, output)
        self.assertEqual((output / "z.txt").read_text(), "hello")
        if os.name != "nt":
            self.assertTrue((output / "bin/run").stat().st_mode & stat.S_IXUSR)
        with self.assertRaises(ValueError):
            self.a.extract_archive(one, output)

    def test_rejects_unsafe_zip_members(self):
        for names in [
            ["../escape"],
            ["/absolute"],
            ["a\\b"],
            ["C:evil"],
            ["nul.txt"],
            ["a", "A"],
            ["a", "a/b"],
            ["a/b", "A/c"],
            ["a", "a"],
            [".env"],
            ["x/__pycache__/a.pyc"],
            ["x/.git/config"],
        ]:
            with self.subTest(names=names):
                archive = self.base / "unsafe.zip"
                with warnings.catch_warnings(), zipfile.ZipFile(archive, "w") as z:
                    warnings.simplefilter("ignore", UserWarning)
                    for name in names:
                        z.writestr(name, b"bad")
                    z.writestr(
                        "ARCHIVE-MANIFEST.json",
                        json.dumps(
                            {
                                "schema_version": 1,
                                "members": [
                                    {
                                        "path": name,
                                        "bytes": 3,
                                        "sha256": hashlib.sha256(b"bad").hexdigest(),
                                    }
                                    for name in sorted(names)
                                ],
                            }
                        ),
                    )
                with self.assertRaises(ValueError):
                    self.a.verify_archive(archive)

    def test_rejects_links_and_unexpected_members(self):
        archive = self.base / "links.zip"
        with zipfile.ZipFile(archive, "w") as z:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "target")
        with self.assertRaises(ValueError):
            self.a.verify_archive(archive)
        root = self.fixture()
        archive = self.base / "extra.zip"
        self.a.create_archive(root, archive)
        with zipfile.ZipFile(archive, "a") as z:
            z.writestr("extra", "surprise")
        with self.assertRaises(ValueError):
            self.a.verify_archive(archive)

    def test_rejects_digest_and_length_corruption(self):
        root = self.fixture()
        original = self.base / "original.zip"
        self.a.create_archive(root, original)
        for field, value in [("bytes", 999), ("sha256", "0" * 64)]:
            archive = self.base / (field + ".zip")
            with zipfile.ZipFile(original) as src, zipfile.ZipFile(archive, "w") as dst:
                for info in src.infolist():
                    data = src.read(info)
                    if info.filename == "ARCHIVE-MANIFEST.json":
                        manifest = json.loads(data)
                        manifest["members"][0][field] = value
                        data = json.dumps(manifest).encode()
                    dst.writestr(info, data)
            with self.assertRaises(ValueError):
                self.a.verify_archive(archive)

    def test_rejects_sensitive_source_files(self):
        root = self.fixture()
        (root / ".env").write_text("SECRET=test")
        with self.assertRaises(ValueError):
            self.a.create_archive(root, self.base / "bad.zip")

    def release(self):
        root = self.fixture()
        archive = self.base / "application.zip"
        lock = self.base / "lock.json"
        lock.write_text("{}")
        runtime = {
            "schema_version": 1,
            "application_version": "0.6.0",
            "os": "windows",
            "arch": "x86_64",
            "python": {"executable": "env/Scripts/python.exe", "version": "3.11.14"},
            "node_major": 24,
            "backend": {
                "version": "0.2.0",
                "factory": "mlstudio.main:create_app",
                "resources": "app/backend",
                "port": 18000,
            },
            "frontend": {
                "version": "0.2.0",
                "entry": "app/frontend/server.js",
                "port": 13000,
                "api_base_url": "http://127.0.0.1:18000/api/v1",
            },
            "control": {
                "bridge": "app/cli/bridge.py",
                "node_signals": "app/cli/node-signals.cjs",
            },
        }
        (root / "manifest.json").write_text(json.dumps(runtime))
        for name in (
            "app/backend/alembic.ini",
            "app/backend/alembic/env.py",
            "app/backend/alembic/versions/one.py",
            "app/frontend/server.js",
            "app/frontend/package.json",
            "app/frontend/.next/BUILD_ID",
            "app/frontend/.next/static/asset.js",
            "app/frontend/node_modules/next/package.json",
            "app/frontend/public/monaco/assets/editor.worker.js",
            "app/frontend/public/monaco/LICENSE",
            "app/frontend/public/monaco/ThirdPartyNotices.txt",
            "app/cli/bridge.py",
            "app/cli/node-signals.cjs",
        ):
            resource = root / name
            resource.parent.mkdir(parents=True, exist_ok=True)
            resource.write_bytes(b"fixture")
        target = self.base / "backend.whl"
        with zipfile.ZipFile(target, "w") as z:
            z.writestr("backend.dist-info/RECORD", "backend.dist-info/RECORD,,\n")
        (root / "app/backend/backend.whl").write_bytes(target.read_bytes())
        locked_wheel = {
            "name": "backend",
            "version": "0.2.0",
            "filename": target.name,
            "bytes": target.stat().st_size,
            "sha256": self.a.sha256(target),
            "url": "https://files.pythonhosted.org/backend.whl",
        }
        lock_data = {
            "schema_version": 1,
            "target": "windows-x64",
            "python_version": "3.11.14",
            "inputs_sha256": "a" * 64,
            "resolver": {"name": "uv", "version": "1", "exclude_newer": "2026-01-01"},
            "wheels": [locked_wheel],
        }
        lock.write_text(json.dumps(lock_data))
        wheelhouse = self.base / "wheelhouse"
        (wheelhouse / "wheels").mkdir(parents=True)
        (wheelhouse / "wheels/backend.whl").write_bytes(target.read_bytes())
        (wheelhouse / "lock.json").write_bytes(lock.read_bytes())
        (wheelhouse / "requirements.txt").write_text(
            "--only-binary=:all:\n--require-hashes\nbackend==0.2.0 --hash=sha256:"
            + locked_wheel["sha256"]
            + "\n"
        )
        self.a.create_archive(root, archive)
        artifacts = [
            self.a.artifact_record(archive, "application"),
            self.a.artifact_record(lock, "lock"),
        ]
        for kind in ("cli", "wheelhouse"):
            target = self.base / (kind + ".zip")
            self.a.create_archive(wheelhouse if kind == "wheelhouse" else root, target)
            artifacts.append(self.a.artifact_record(target, kind))
        for kind, filename in [
            ("licenses", "licenses.json"),
            ("python", "python.tar.gz"),
        ]:
            target = self.base / filename
            target.write_bytes(b"{}")
            artifacts.append(self.a.artifact_record(target, kind))
        target = self.base / "backend.whl"
        artifacts.append(self.a.artifact_record(target, "backend-wheel"))
        data = {
            "schema_version": 1,
            "application_version": "0.6.0",
            "target": "windows-x64",
            "source_revision": "a" * 40,
            "source_dirty": False,
            "source_sha256": "b" * 64,
            "components": {"cli": "0.1.0", "backend": "0.2.0", "frontend": "0.2.0"},
            "python": {
                "version": "3.11.14",
                "abi": "cp311",
                "distribution": {
                    "url": "https://example.invalid/20260101/python.zip",
                    "filename": "python.zip",
                    "bytes": 10,
                    "sha256": "c" * 64,
                },
            },
            "node": {"version_range": ">=24.0.0 <25.0.0", "tested": ["24.11.0"]},
            "rust": {"compiler": "rustc 1.90.0", "target": "x86_64-pc-windows-msvc"},
            "runtime_manifest": runtime,
            "artifacts": artifacts,
            "locks": {"filename": "lock.json", "sha256": self.a.sha256(lock)},
            "compatibility": {
                "os": "windows",
                "arch": "x86_64",
                "baseline": "Windows 10 x64",
            },
        }
        managed = next(record for record in artifacts if record["kind"] == "python")
        for key in ("filename", "bytes", "sha256"):
            data["python"]["distribution"][key] = managed[key]
        return data

    def test_release_validates_bytes_and_strict_fields(self):
        data = self.release()
        path = self.base / "release.json"
        path.write_text(json.dumps(data))
        self.assertEqual(self.a.verify_release(path), data)
        data["extra"] = True
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "fields"):
            self.a.verify_release(path)
        del data["extra"]
        data["artifacts"][0]["bytes"] += 1
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "byte/digest"):
            self.a.verify_release(path)

    def test_release_rejects_lock_tampering_and_runtime_disagreement(self):
        data = self.release()
        path = self.base / "release.json"
        data["runtime_manifest"]["python"]["version"] = "3.11.13"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "Python mismatch"):
            self.a.verify_release(path)
        data["runtime_manifest"]["python"]["version"] = "3.11.14"
        data["locks"]["sha256"] = "0" * 64
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "lock digest"):
            self.a.verify_release(path)

    def test_wheel_record_hashes_and_lengths(self):
        wheel = self.base / "example.whl"
        payload = b"print('hello')\n"
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
        record = f"example.py,sha256={digest},{len(payload)}\nexample.dist-info/RECORD,,\n"
        with zipfile.ZipFile(wheel, "w") as z:
            z.writestr("example.py", payload)
            z.writestr("example.dist-info/RECORD", record)
        self.assertEqual(self.a.verify_wheel(wheel), ["example.dist-info/RECORD", "example.py"])
        with zipfile.ZipFile(wheel, "w") as z:
            z.writestr("example.py", payload + b"tampered")
            z.writestr("example.dist-info/RECORD", record)
        with self.assertRaises(ValueError):
            self.a.verify_wheel(wheel)

    def test_release_rejects_missing_application_resources(self):
        data = self.release()
        (self.base / "input/app/frontend/public/monaco/LICENSE").unlink()
        archive = self.base / "application.zip"
        archive.unlink()
        self.a.create_archive(self.base / "input", archive)
        data["artifacts"][0] = self.a.artifact_record(archive, "application")
        manifest = self.base / "release.json"
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "missing application resource"):
            self.a.verify_release(manifest)

    def test_release_rejects_managed_python_metadata_disagreement(self):
        data = self.release()
        data["python"]["distribution"]["bytes"] += 1
        manifest = self.base / "release.json"
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "pinned distribution"):
            self.a.verify_release(manifest)

    def test_wheel_allows_safe_directory_entries_without_record_rows(self):
        wheel = self.base / "directories.whl"
        payload = b"ok"
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("example/", b"")
            archive.writestr("example/data.txt", payload)
            archive.writestr(
                "example.dist-info/RECORD",
                f"example/data.txt,sha256={digest},2\nexample.dist-info/RECORD,,\n",
            )
        self.assertEqual(
            self.a.verify_wheel(wheel), ["example.dist-info/RECORD", "example/data.txt"]
        )

    def test_certifi_public_ca_bundle_requires_identity_and_rejects_private_keys(self):
        for package, payload, permitted in [
            (
                "certifi",
                b"-----BEGIN CERTIFICATE-----\npublic\n-----END CERTIFICATE-----",
                True,
            ),
            (
                "other",
                b"-----BEGIN CERTIFICATE-----\npublic\n-----END CERTIFICATE-----",
                False,
            ),
            (
                "certifi",
                b"-----BEGIN CERTIFICATE-----\n-----BEGIN PRIVATE KEY-----",
                False,
            ),
            ("certifi", b"not a certificate", False),
        ]:
            with self.subTest(package=package, payload=payload):
                wheel = self.base / "certifi.whl"
                files = {
                    "certifi/cacert.pem": payload,
                    "certifi.dist-info/METADATA": f"Name: {package}\nVersion: 1.0\n".encode(),
                }
                rows = []
                with zipfile.ZipFile(wheel, "w") as archive:
                    for name, data in files.items():
                        archive.writestr(name, data)
                        digest = (
                            base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                            .decode()
                            .rstrip("=")
                        )
                        rows.append(f"{name},sha256={digest},{len(data)}")
                    archive.writestr(
                        "certifi.dist-info/RECORD",
                        "\n".join(rows) + "\ncertifi.dist-info/RECORD,,\n",
                    )
                if permitted:
                    self.assertIn("certifi/cacert.pem", self.a.verify_wheel(wheel))
                else:
                    with self.assertRaises(ValueError):
                        self.a.verify_wheel(wheel)

    def test_release_rejects_wheelhouse_lock_and_requirements_disagreement(self):
        data = self.release()
        (self.base / "wheelhouse/requirements.txt").write_text("backend>=0.1\n")
        archive = self.base / "wheelhouse.zip"
        archive.unlink()
        self.a.create_archive(self.base / "wheelhouse", archive)
        data["artifacts"] = [
            self.a.artifact_record(archive, "wheelhouse")
            if record["kind"] == "wheelhouse"
            else record
            for record in data["artifacts"]
        ]
        manifest = self.base / "release.json"
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "requirements"):
            self.a.verify_release(manifest)

    def test_wheel_directory_entries_cannot_conflict_with_files_or_case(self):
        for names in [
            ("data", "data/"),
            ("Data/", "data/"),
            ("data", "data/file"),
            ("../escape/",),
        ]:
            with self.subTest(names=names):
                wheel = self.base / "unsafe-directories.whl"
                with zipfile.ZipFile(wheel, "w") as archive:
                    for name in names:
                        archive.writestr(name, b"")
                    archive.writestr("example.dist-info/RECORD", "example.dist-info/RECORD,,\n")
                with self.assertRaises(ValueError):
                    self.a.verify_wheel(wheel)

    def test_public_bundle_exception_is_not_allowed_in_application_archives(self):
        root = self.fixture()
        (root / "certifi").mkdir()
        (root / "certifi/cacert.pem").write_bytes(b"-----BEGIN CERTIFICATE-----")
        with self.assertRaises(ValueError):
            self.a.create_archive(root, self.base / "public-cert.zip")


if __name__ == "__main__":
    unittest.main()
