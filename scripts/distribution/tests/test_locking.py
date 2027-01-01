import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("locking", Path(__file__).parents[1] / "locking.py")


class LockingTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            SPEC.origin and Path(SPEC.origin).exists(), "locking implementation missing"
        )
        self.mod = importlib.util.module_from_spec(SPEC)
        SPEC.loader.exec_module(self.mod)

    def test_input_digest_detects_dependency_and_target_drift(self):
        source = {"requires-python": ">=3.12", "dependencies": ["numpy>=2,<3"]}
        a = self.mod.inputs_digest(source, "windows-x64")
        self.assertNotEqual(a, self.mod.inputs_digest(source, "linux-x64"))
        source["dependencies"].append("pandas>=2.2,<4")
        self.assertNotEqual(a, self.mod.inputs_digest(source, "windows-x64"))

    def test_verify_bytes_rejects_changed_and_truncated_wheels(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "demo-1-py3-none-any.whl"
            path.write_bytes(b"wheel")
            record = {
                "filename": path.name,
                "bytes": 5,
                "sha256": hashlib.sha256(b"wheel").hexdigest(),
            }
            self.mod.verify_bytes(path, record)
            path.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.mod.verify_bytes(path, record)
            path.write_bytes(b"w")
            with self.assertRaisesRegex(ValueError, "length"):
                self.mod.verify_bytes(path, record)

    def test_requirements_pin_only_selected_wheel_hashes(self):
        result = self.mod.requirements_text(
            [{"name": "demo", "version": "1.2", "sha256": "a" * 64}]
        )
        self.assertEqual(
            result,
            "--only-binary=:all:\n--require-hashes\ndemo==1.2 --hash=sha256:" + "a" * 64 + "\n",
        )

    def test_download_filename_cannot_escape_wheelhouse(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            self.mod.download_wheel(
                {
                    "filename": "../evil.whl",
                    "url": "https://files.pythonhosted.org/evil",
                },
                Path(folder),
            )

    def test_wheel_choice_is_deterministic_across_resolver_order(self):
        native = {"url": "https://files.pythonhosted.org/a/demo-1-cp314-cp314-win_amd64.whl"}
        generic = {"url": "https://files.pythonhosted.org/b/demo-1-py3-none-any.whl"}
        self.assertEqual(self.mod.choose_wheel([generic, native]), native)
        self.assertEqual(self.mod.choose_wheel([native, generic]), native)

    def test_build_constraint_drift_changes_digest(self):
        project = {
            "requires-python": ">=3.14",
            "dependencies": ["hatchling==1.30.0"],
            "build-system": ["hatchling>=1.27,<2"],
        }
        before = self.mod.inputs_digest(project, "windows-x64")
        project["build-system"] = ["hatchling>=1.31,<2"]
        self.assertNotEqual(before, self.mod.inputs_digest(project, "windows-x64"))

    def test_approved_sqlalchemy_platform_marker_does_not_leak_host_greenlet(self):
        folder = Path(__file__).resolve().parents[3] / "distribution/locks"
        windows = json.loads((folder / "windows-x64.json").read_text())
        mac_arm = json.loads((folder / "macos-arm64.json").read_text())
        self.assertIn("greenlet", [wheel["name"] for wheel in windows["wheels"]])
        self.assertNotIn("greenlet", [wheel["name"] for wheel in mac_arm["wheels"]])


if __name__ == "__main__":
    unittest.main()
