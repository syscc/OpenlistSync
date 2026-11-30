import tempfile
import unittest
from pathlib import Path

from service.storage.drivers.local import LocalDriver
from service.storage.localAccess import LocalPathError


class LocalRemoveEmptyDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "mount"
        self.root.mkdir()
        self.driver = LocalDriver({"root_path": str(self.root)})

    def tearDown(self):
        self.temp.cleanup()

    def test_removes_empty_directory_only(self):
        (self.root / "empty").mkdir()
        self.assertTrue(self.driver.rmdir_if_empty("/empty"))
        self.assertFalse((self.root / "empty").exists())

    def test_nonempty_directory_is_left_untouched(self):
        directory = self.root / "not-empty"
        directory.mkdir()
        child = directory / "data"
        child.write_text("preserve", encoding="utf-8")
        self.assertFalse(self.driver.rmdir_if_empty("/not-empty"))
        self.assertEqual(child.read_text(encoding="utf-8"), "preserve")

    def test_root_and_protected_path_are_denied(self):
        with self.assertRaises(ValueError):
            self.driver.rmdir_if_empty("/")
        protected = self.root / "protected"
        protected.mkdir()
        self.driver.boundary.roots.add(protected.resolve())
        with self.assertRaises(LocalPathError):
            self.driver.rmdir_if_empty("/protected")

    def test_missing_and_file_paths_are_not_silently_ignored(self):
        with self.assertRaises(FileNotFoundError):
            self.driver.rmdir_if_empty("/missing")
        (self.root / "file").write_text("x", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            self.driver.rmdir_if_empty("/file")


if __name__ == "__main__":
    unittest.main()
