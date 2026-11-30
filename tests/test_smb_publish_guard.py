"""SMB error translation and rename fallback guards; no network server required."""
import errno
import ntpath
import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from service.storage.drivers.smb import SmbDriver

NO_SUCH_FILE = 0xC000000F
ACCESS_DENIED = 0xC0000022
SHARE = r"\\server\share"
TEMP = SHARE + r"\folder\stage.part"
DEST = SHARE + r"\folder\final"


def smb_error(number, status, path):
    error = OSError(number, "SMB operation failed", path)
    error.ntstatus = status
    return error


class SmbPublishGuardTests(unittest.TestCase):
    def setUp(self):
        self.driver = SmbDriver({"host": "server", "share": "share"})
        self.client = Mock()

    def test_stat_maps_no_such_file_to_enoent(self):
        self.client.stat.side_effect = smb_error(0, NO_SUCH_FILE, DEST)
        with self.driver._connection(), self.assertRaises(FileNotFoundError) as raised:
            self.driver._stat(self.client, DEST)
        self.assertEqual(raised.exception.errno, errno.ENOENT)
        self.assertEqual(raised.exception.filename, DEST)

    def test_stat_preserves_permission_and_unmapped_errors(self):
        for number, status in ((errno.EACCES, ACCESS_DENIED), (0, ACCESS_DENIED), (0, None)):
            with self.subTest(number=number, status=status):
                error = smb_error(number, status, DEST)
                self.client.stat.side_effect = error
                with self.driver._connection(), self.assertRaises(OSError) as raised:
                    self.driver._stat(self.client, DEST)
                self.assertIs(raised.exception, error)

    def fallback_modules(self):
        transaction = MagicMock()
        calls = []

        class RenameInfo(dict):
            pass

        modules = {
            "smbclient._io": SimpleNamespace(
                SMBFileTransaction=MagicMock(return_value=transaction),
                set_info=Mock(side_effect=lambda tx, request: calls.append((tx, request))),
            ),
            "smbprotocol.file_info": SimpleNamespace(FileRenameInformation=RenameInfo),
            "smbprotocol.open": SimpleNamespace(
                CreateOptions=SimpleNamespace(FILE_OPEN_REPARSE_POINT=1),
                FilePipePrinterAccessMask=SimpleNamespace(DELETE=1),
            ),
        }
        return modules, transaction, calls

    def _publish_with_fallback(self, filename, *, root=False):
        target = SHARE + (ntpath.sep if root else ntpath.sep + "folder" + ntpath.sep) + filename
        temporary = SHARE + ntpath.sep + ("stage.part" if root else r"folder\stage.part")
        error = smb_error(0, NO_SUCH_FILE, target)
        self.client.replace.side_effect = error
        tree = SimpleNamespace(is_dfs_share=False, share_name=SHARE)
        handle_path = "stage.part" if root else r"folder\stage.part"
        raw = SimpleNamespace(fd=SimpleNamespace(tree_connect=tree, file_name=handle_path))
        self.client.open_file.return_value = nullcontext(raw)
        modules, transaction, calls = self.fallback_modules()
        with patch.dict(sys.modules, modules):
            self.driver._publish(self.client, temporary, target, {}, replace_existing=True)
        self.assertEqual(1, len(calls))
        _, request = calls[0]
        self.assertIs(request["replace_if_exists"], False)
        return request["file_name"]

    def test_publish_falls_back_to_same_share_no_replace_rename(self):
        self.assertEqual(self._publish_with_fallback("final"), r"folder\final")

    def test_root_share_drive_looking_filename_keeps_empty_parent(self):
        self.assertEqual(self._publish_with_fallback("a:payload.bin", root=True), "a:payload.bin")

    def test_drive_looking_filename_keeps_validated_parent(self):
        for leaf in ("payload.bin", "a:payload.bin", "1:payload.bin", "9:backup.bin"):
            with self.subTest(leaf=leaf):
                destination = SHARE + ntpath.sep + "folder" + ntpath.sep + leaf
                expected = "folder" + ntpath.sep + leaf
                self.assertEqual(SmbDriver._relative_to_share(destination), expected)
                self.assertEqual(self._publish_with_fallback(leaf), expected)

    def test_publish_does_not_retry_unrelated_errors(self):
        for number, status, path in ((0, NO_SUCH_FILE, TEMP), (0, ACCESS_DENIED, DEST),
                                     (errno.ENOENT, None, DEST)):
            with self.subTest(number=number, status=status, path=path):
                error = smb_error(number, status, path)
                self.client.rename.side_effect = error
                with self.assertRaises(OSError) as raised:
                    self.driver._publish(self.client, TEMP, DEST, {}, replace_existing=False)
                self.assertIs(raised.exception, error)
                self.client.open_file.assert_not_called()

    def test_publish_refuses_dfs_and_mismatched_handles(self):
        for dfs, share, name in (
            (True, SHARE, r"folder\stage.part"),
            (False, r"\\server\another", r"folder\stage.part"),
            (False, SHARE, r"other\stage.part"),
        ):
            with self.subTest(dfs=dfs, share=share, name=name):
                error = smb_error(0, NO_SUCH_FILE, DEST)
                self.client.replace.side_effect = error
                raw = SimpleNamespace(fd=SimpleNamespace(
                    tree_connect=SimpleNamespace(is_dfs_share=dfs, share_name=share), file_name=name
                ))
                self.client.open_file.return_value = nullcontext(raw)
                modules, transaction, calls = self.fallback_modules()
                with patch.dict(sys.modules, modules):
                    with self.assertRaises(OSError) as raised:
                        self.driver._publish(self.client, TEMP, DEST, {}, replace_existing=True)
                self.assertIs(raised.exception, error)
                self.assertFalse(calls)
                transaction.assert_not_called()


if __name__ == "__main__":
    unittest.main()
