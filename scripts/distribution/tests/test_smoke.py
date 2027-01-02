import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import smoke


class PythonArchiveTests(unittest.TestCase):
    def test_python_device_paths_rejected_before_extraction(self):
        for name in ("python/NUL", "python/file.", "python/CON.txt", "python/bad?name"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = self.archive(root, name)
                with patch.object(
                    tarfile.TarFile, "extractall", side_effect=AssertionError("unsafe extraction")
                ):
                    with self.assertRaises(ValueError):
                        smoke.extract_python(archive, root / "output")

    def archive(self, root, name, target=None):
        archive = root / "python.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            member = tarfile.TarInfo(name)
            if target:
                member.type = tarfile.SYMTYPE
                member.linkname = target
                bundle.addfile(member)
            else:
                member.size = 2
                bundle.addfile(member, io.BytesIO(b"ok"))
        return archive

    def test_python_archive_cannot_escape_or_create_special_files(self):
        for name, target in [
            ("python/../../escape", None),
            ("/python/escape", None),
            ("python/bin/python", "../../../escape"),
            ("python/C:escape", None),
        ]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                with self.assertRaises(ValueError):
                    smoke.extract_python(self.archive(root, name, target), root / "output")
                self.assertFalse((root / "escape").exists())

    def case_archive(self, root, names):
        archive = root / "aliases.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            for name in names:
                member = tarfile.TarInfo(name)
                member.size = 2
                bundle.addfile(member, io.BytesIO(b"ok"))
        return archive

    def test_case_alias_policy_matches_native_filesystem_contract(self):
        names = ["python/share/terminfo/2/2621A", "python/share/terminfo/2/2621a"]
        for platform in ("linux", "win32", "darwin"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                archive = self.case_archive(root, names)
                with (
                    patch.object(smoke.sys, "platform", platform),
                    patch.object(tarfile.TarFile, "extractall") as extract,
                ):
                    if platform == "linux":
                        smoke.extract_python(archive, root / "output")
                        self.assertEqual(
                            [m.name for m in extract.call_args.kwargs["members"]], names
                        )
                        self.assertEqual(extract.call_args.kwargs["filter"], "data")
                    else:
                        with self.assertRaisesRegex(ValueError, "Duplicate interpreter member"):
                            smoke.extract_python(archive, root / "output")
                        extract.assert_not_called()
                        self.assertFalse((root / "output").exists())

    def test_exact_duplicate_members_rejected_on_every_host(self):
        for platform in ("linux", "win32", "darwin"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                archive = self.case_archive(root, ["python/LICENSE", "python/LICENSE"])
                with (
                    patch.object(smoke.sys, "platform", platform),
                    patch.object(tarfile.TarFile, "extractall") as extract,
                ):
                    with self.assertRaisesRegex(ValueError, "Duplicate interpreter member"):
                        smoke.extract_python(archive, root / "output")
                    extract.assert_not_called()
                    self.assertFalse((root / "output").exists())

    def test_regular_pinned_python_payload_extracts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke.extract_python(self.archive(root, "python/LICENSE"), root / "output")
            self.assertEqual((root / "output/python/LICENSE").read_bytes(), b"ok")


if __name__ == "__main__":
    unittest.main()
