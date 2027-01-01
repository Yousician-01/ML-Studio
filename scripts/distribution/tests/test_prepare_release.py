"""Explicit synthetic metadata fixtures; no real release or network mutation."""

import hashlib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("prepare_release", SCRIPTS / "prepare_release.py")
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "candidate"
        self.directory.mkdir()
        self.revision = "a" * 40
        self.release = dict(
            application_version="0.6.0",
            target="windows-x64",
            source_dirty=False,
            source_revision=self.revision,
            source_sha256="b" * 64,
            artifacts=[dict(filename="payload.bin")],
        )
        prepare.write(self.directory / "release.json", self.release)
        (self.directory / "payload.bin").write_bytes(b"synthetic unit fixture")
        self.policy = prepare.read(prepare.ROOT / "distribution/release-policy.json")
        digest = hashlib.sha256((self.directory / "release.json").read_bytes()).hexdigest()
        common = dict(
            status="passed",
            release_sha256=digest,
            source_revision=self.revision,
            source_sha256=self.release["source_sha256"],
            platform="windows-x64",
            training="SUCCEEDED",
            mlflow="SYNCHRONIZED",
        )
        required = (
            "fresh_inference",
            "restart_persistence",
            "owned_cleanup",
            "failed_promotion_preserved_selection",
            "real_process_interruption",
            "stale_lock_recovery",
            "first_start_provisioned",
            "cached_restart",
            "owned_console_interruption",
            "npm_removal_retained_data",
            "reinstalled_offline",
        )
        for filename in ("acceptance.json", "managed-acceptance.json", "npm-acceptance.json"):
            prepare.write(
                self.directory / filename,
                {**common, **dict.fromkeys(required, True), "resumed_test": False},
            )
        prepare.write(
            self.directory / "ci-provenance.json",
            dict(
                schema_version=1,
                repository="Yousician-01/ML-Studio",
                source_revision=self.revision,
                source_sha256=self.release["source_sha256"],
                release_sha256=digest,
                target="windows-x64",
                event="workflow_dispatch",
                workflow_file=".github/workflows/cli.yml",
                run_id="123",
                status="native-acceptance-passed",
            ),
        )
        self.mock = patch.object(prepare.artifacts, "verify_release", return_value=self.release)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def check(self):
        return prepare.checked_candidate(self.directory, "windows-x64", self.revision, self.policy)

    def change(self, filename, **values):
        path = self.directory / filename
        prepare.write(path, {**prepare.read(path), **values})

    def test_fixed_github_urls_and_exact_manifest_digest(self):
        self.check()
        descriptor = prepare.descriptor(self.directory, self.release, self.policy)
        self.assertEqual(
            descriptor["manifest"]["location"],
            "https://github.com/Yousician-01/ML-Studio/releases/download/runtime-v0.6.0-windows-x64/release.json",
        )
        self.assertEqual(
            descriptor["manifest"]["sha256"],
            hashlib.sha256((self.directory / "release.json").read_bytes()).hexdigest(),
        )
        self.assertFalse(descriptor["development"])
        self.assertNotIn("latest", descriptor["artifact_base"])

    def test_dirty_and_wrong_source_revision_are_rejected(self):
        self.release["source_dirty"] = True
        with self.assertRaisesRegex(ValueError, "clean artifacts"):
            self.check()
        self.release["source_dirty"] = False
        with self.assertRaisesRegex(ValueError, "approved source commit"):
            prepare.checked_candidate(self.directory, "windows-x64", "c" * 40, self.policy)

    def test_unaccepted_platform_is_not_release_enabled(self):
        self.release["target"] = "linux-x64"
        with self.assertRaisesRegex(ValueError, "release-enabled"):
            prepare.checked_candidate(self.directory, "linux-x64", self.revision, self.policy)

    def test_missing_or_mismatched_evidence_is_rejected(self):
        self.change("managed-acceptance.json", release_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "exact release"):
            self.check()
        (self.directory / "managed-acceptance.json").unlink()
        with self.assertRaisesRegex(ValueError, "Missing native"):
            self.check()

    def test_resumed_npm_proof_is_not_a_clean_release_gate(self):
        self.change("npm-acceptance.json", resumed_test=True)
        with self.assertRaisesRegex(ValueError, "non-resumed"):
            self.check()

    def test_pr_ci_is_not_final_release_provenance(self):
        self.change("ci-provenance.json", event="pull_request")
        with self.assertRaisesRegex(ValueError, "manual native CI"):
            self.check()

    def test_changed_ci_commit_or_manifest_is_rejected(self):
        for key in ("source_revision", "release_sha256"):
            self.change("ci-provenance.json", **{key: "0" * 40})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "manual native CI"):
                self.check()

    def test_offline_plan_keeps_exact_input_bytes_and_publication_disabled(self):
        output = Path(self.temp.name) / "plan"
        prepare.prepare(output, [("windows-x64", str(self.directory))], self.revision)
        self.assertEqual(
            (output / "windows-x64/release.json").read_bytes(),
            (self.directory / "release.json").read_bytes(),
        )
        self.assertFalse(prepare.read(output / "production-plan.json")["publication_enabled"])
        self.assertEqual(
            (output / "windows-x64/payload.bin").read_bytes(), b"synthetic unit fixture"
        )

    def test_production_package_assembly_requires_clean_launcher_source(self):
        import npm_package

        output = Path(self.temp.name) / "dirty-package"
        with patch("build.source_identity", side_effect=ValueError("Dirty source checkout")):
            with self.assertRaisesRegex(ValueError, "Dirty source"):
                npm_package.assemble(output, [], development=False)
        self.assertFalse(output.exists())

    def test_local_environment_cannot_record_genuine_ci_receipt(self):
        with patch.dict("os.environ", {}, clear=True), patch("build.require_native"):
            with self.assertRaisesRegex(ValueError, "CI provenance requires"):
                prepare.record_ci(self.directory, "windows-x64")


class SmokeModeTests(unittest.TestCase):
    def test_production_smoke_does_not_enable_development_mode(self):
        from types import SimpleNamespace

        class BaseHarness:
            def __init__(self, binary, python, node, directory):
                self.node = node
                self.home = directory / "workspace"
                self.env = {}

        cli = SCRIPTS.parents[1] / "cli"
        spec = importlib.util.spec_from_file_location("npm_smoke", cli / "npm_smoke.py")
        module = importlib.util.module_from_spec(spec)
        # Command-construction tests need no process-inspection dependency.
        with patch.dict(
            sys.modules,
            {"packaged_smoke": SimpleNamespace(Harness=BaseHarness, require=self.assertTrue)},
        ):
            spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            harness = module.NpmHarness(
                Path(sys.executable), root, root / "bin.cjs", development=False
            )
            self.assertNotIn("--development", harness.command("start"))
            harness = module.NpmHarness(
                Path(sys.executable), root, root / "bin.cjs", development=True
            )
            self.assertIn("--development", harness.command("start"))


if __name__ == "__main__":
    unittest.main()
