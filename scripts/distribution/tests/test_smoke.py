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

    def test_regular_pinned_python_payload_extracts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke.extract_python(self.archive(root, "python/LICENSE"), root / "output")
            self.assertEqual((root / "output/python/LICENSE").read_bytes(), b"ok")


if __name__ == "__main__":
    unittest.main()
