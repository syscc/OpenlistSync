import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from service.storage.drivers.local import LocalDriver
from service.storage import mirrorReplace
from service.storage.mirrorReplace import replace_local_conflict


class FixtureClient:
    def __init__(self, root):
        self.mounts = {
            "dest": {"driverType": "local", "driver": LocalDriver({"root_path": str(root)})},
            "source": {"driverType": "local", "driver": LocalDriver({"root_path": str(root.parent / "source")})},
        }
        self.root = root
        self.invalidated = []

    def resolve(self, path):
        mount, relative = path.strip("/").split("/", 1)
        return self.mounts[mount], "/" + relative

    @staticmethod
    def getDriver(mount):
        return mount["driver"]

    def _invalidatePath(self, mount, path):
        self.invalidated.append(path)


def meta(path):
    info = path.stat()
    return {"is_dir": path.is_dir(), "size": info.st_size if path.is_file() else None,
            "fingerprint": None}


def obsolete(root):
    if root.is_dir():
        return {"": meta(root), **{p.relative_to(root).as_posix(): meta(p) for p in root.rglob("*")}}
    return {"": meta(root)}


class LocalMirrorReplaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.dest = self.root / "dest"
        self.source.mkdir()
        self.dest.mkdir()
        self.client = FixtureClient(self.dest)

    def do_replace(self, old_name, new_name, directories, files):
        return replace_local_conflict(
            self.client, "/dest/" + old_name, "/dest/" + new_name,
            directories, [(r, "/source/" + p.split("/")[-1], size) for r, p, size in files],
            obsolete(self.dest / old_name), lambda: False)

    def test_case_only_file_rename(self):
        old = self.dest / "Before"
        old.write_bytes(b"old")
        (self.source / "source").write_bytes(b"updated")
        self.do_replace("Before", "BEFORE", (), [("", "/local/source/source", 7)])
        self.assertEqual(b"updated", (self.dest / "BEFORE").read_bytes())
        self.assertEqual({'BEFORE'}, {p.name for p in self.dest.iterdir()})

    def test_file_directory_and_directory_file_replacements(self):
        old_file = self.dest / "node"
        old_file.write_bytes(b"previous")
        (self.source / "child").write_bytes(b"new-child")
        replace_local_conflict(self.client, "/dest/node", "/dest/node", {"", "nested"},
            [("nested/child", "/source/child", 9)], obsolete(old_file), lambda: False)
        self.assertEqual(b"new-child", (self.dest / "node/nested/child").read_bytes())
        self.assertEqual(['node'], [p.name for p in self.dest.iterdir()])

        old_dir = self.dest / "leaf"
        old_dir.mkdir()
        (old_dir / "tracked").write_bytes(b"old-dir")
        (self.source / "replacement").write_bytes(b"new-file")
        replace_local_conflict(self.client, "/dest/leaf", "/dest/leaf", (),
            [("", "/source/replacement", 8)], obsolete(old_dir), lambda: False)
        self.assertEqual(b"new-file", old_dir.read_bytes())
        self.assertEqual({'node','leaf'}, {p.name for p in self.dest.iterdir()})

    def test_untracked_descendant_rejects_without_mutation(self):
        old = self.dest / "tree"
        old.mkdir()
        (old / "listed").write_bytes(b"x")
        manifest = {"": meta(old), "listed": meta(old / "listed")}
        (old / "untracked").write_bytes(b"keep")
        (self.source / "incoming").write_bytes(b"new")
        with self.assertRaisesRegex(RuntimeError, "untracked"):
            replace_local_conflict(self.client, "/dest/tree", "/dest/tree", {""},
                [("incoming", "/source/incoming", 3)], manifest, lambda: False)
        self.assertEqual(b"keep", (old / "untracked").read_bytes())

    def test_publish_failure_rolls_back_old_root(self):
        old = self.dest / "node"
        old.write_bytes(b"original")
        (self.source / "replacement").write_bytes(b"staged")
        rename = mirrorReplace._rename_new
        def fail_publish(srcfd, src, dstfd, dst):
            if src == 'new':
                self.assertEqual(b'original', os.pread(backup_fd(srcfd), 8, 0))
                raise OSError('injected publish failure')
            return rename(srcfd, src, dstfd, dst)
        def backup_fd(parent):
            fd = os.open('previous', os.O_RDONLY, dir_fd=parent)
            self.addCleanup(os.close, fd)
            return fd
        with mock.patch.object(mirrorReplace, '_rename_new', side_effect=fail_publish):
            with self.assertRaisesRegex(OSError, 'injected publish failure'):
                replace_local_conflict(self.client, "/dest/node", "/dest/node", (),
                    [("", "/source/replacement", 6)], obsolete(old), lambda: False)
        self.assertEqual(b"original", old.read_bytes())
        self.assertEqual({'node'}, {p.name for p in self.dest.iterdir()})

    def test_rollback_does_not_clobber_another_writer_and_keeps_recoverable_old_bytes(self):
        old = self.dest / 'node'
        old.write_bytes(b'old')
        (self.source / 'file').write_bytes(b'ours')
        rename = mirrorReplace._rename_new
        def concurrent_write(srcfd, src, dstfd, dst):
            if src == 'new':
                old.write_bytes(b'other writer')
            return rename(srcfd, src, dstfd, dst)
        with mock.patch.object(mirrorReplace, '_rename_new', side_effect=concurrent_write), \
                self.assertLogs(level='WARNING'), self.assertRaisesRegex(RuntimeError, 'preserved old destination'):
            self.do_replace('node', 'node', (), [('', '/source/file', 4)])
        self.assertEqual(b'other writer', old.read_bytes())
        txn, = self.dest.glob('.ols-mirror-txn-*')
        self.assertEqual(b'old', (txn / 'previous').read_bytes())
        self.assertFalse((txn / 'new').exists())
        driver = self.client.mounts['dest']['driver']
        self.assertNotIn(txn.name, [row['name'] for row in driver.list('/')])
        with self.assertRaises(ValueError):
            driver.delete_file('/' + txn.name + '/previous')

    def test_target_replaced_during_staging_is_left_untouched(self):
        old = self.dest / 'node'
        old.write_bytes(b'one')
        (self.source / 'src').write_bytes(b'two')
        source = self.client.mounts['source']['driver']
        download = source.download
        def change_target(*args, **kwargs):
            (self.dest / 'separate-file').write_bytes(b'new')
            os.replace(self.dest / 'separate-file', old)
            return download(*args, **kwargs)
        with mock.patch.object(source, 'download', side_effect=change_target), self.assertRaisesRegex(RuntimeError, 'changed'):
            self.do_replace('node','node',(),[('', '/source/src',3)])
        self.assertEqual(b'new', old.read_bytes())
        self.assertEqual({'node'}, {p.name for p in self.dest.iterdir()})


if __name__ == "__main__":
    unittest.main()
