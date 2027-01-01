"""Trust-input regression tests for npm assembly; native smoke covers real archives."""

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("npm_package", SCRIPTS / "npm_package.py")
npm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(npm)


class TrustTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manifest = Path(self.directory.name) / "release.json"
        self.release = dict(application_version="0.6.0", target="windows-x64", source_dirty=False)
        self.manifest.write_text(json.dumps(self.release), encoding="utf-8")
        data = self.manifest.read_bytes()
        self.trust = dict(
            schema_version=1,
            application_version="0.6.0",
            target="windows-x64",
            development=False,
            allowed_hosts=["artifacts.invalid"],
            manifest=dict(
                location="https://artifacts.invalid/release.json",
                bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
            artifact_base="https://artifacts.invalid/releases/",
        )

    def test_independent_descriptor_binds_exact_bytes_and_identity(self):
        self.assertIs(npm.checked_trust(self.trust, self.release, self.manifest, False), self.trust)
        self.manifest.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Independent descriptor"):
            npm.checked_trust(self.trust, self.release, self.manifest, False)

    def test_wrong_target_version_or_mode_rejected(self):
        for key, value in (
            ("target", "linux-x64"),
            ("application_version", "other"),
            ("development", True),
        ):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "Independent descriptor"),
            ):
                npm.checked_trust({**self.trust, key: value}, self.release, self.manifest, False)

    def test_dirty_release_cannot_be_production(self):
        with self.assertRaisesRegex(ValueError, "Dirty"):
            npm.checked_trust(
                self.trust, {**self.release, "source_dirty": True}, self.manifest, False
            )

    def test_production_cannot_use_fixture_or_unapproved_transport(self):
        for location in (
            "http://artifacts.invalid/",
            "C:/local/artifacts",
            "https://different.invalid/",
            "https://user:password@artifacts.invalid/",
            "https://artifacts.invalid/#fragment",
        ):
            with (
                self.subTest(location=location),
                self.assertRaisesRegex(ValueError, "approved HTTPS"),
            ):
                npm.checked_trust(
                    {**self.trust, "artifact_base": location}, self.release, self.manifest, False
                )

    def test_empty_candidate_input_never_creates_package(self):
        output = Path(self.directory.name) / "package"
        with self.assertRaisesRegex(ValueError, "At least one"):
            npm.assemble(output, [], True)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
