"""Local crypt/backing overlap contracts, using disposable storage and SQLite."""
import io
import os
import sys
import unittest
from pathlib import Path

import test_stage4_crypt_restore as restore
from common import LNG
from service.engine import engineService, taosyncClient
from service.storage import localAccess, pathIdentity
from service.syncJob import jobClient


PAYLOAD = b'fixture plaintext\x00\xff'


def tree(root):
    return {p.relative_to(root): None if p.is_dir() else p.read_bytes() for p in root.rglob('*')}


class _BackingFixture(unittest.TestCase):
    # Use the same isolated SQLite, mount setup and bounded job/transfer waits as restore.
    mount = restore.CryptRestoreTests.mount
    patch = restore.CryptRestoreTests.patch
    job = restore.CryptRestoreTests.job
    terminal = restore.CryptRestoreTests.terminal
    client = restore.CryptRestoreTests.client

    def assert_candidate_imports(self):
        root = Path(__file__).resolve().parents[1]
        for module in (pathIdentity, jobClient, taosyncClient):
            self.assertEqual(root.joinpath(*module.__name__.split('.')).with_suffix('.py'),
                             Path(module.__file__).resolve())
        for name, module in sys.modules.copy().items():
            if name.partition('.')[0] in {'service', 'common', 'mapper', 'controller', 'media_tools'}:
                source = getattr(module, '__file__', None)
                if source:
                    self.assertTrue(Path(source).resolve().is_relative_to(root), name)
        self.assertEqual(root / 'tests/test_stage4_crypt_restore.py', Path(restore.__file__).resolve())

    def setUp(self):
        self.assert_candidate_imports()
        self.addCleanup(self.assert_candidate_imports)
        self.patch(engineService, 'builtinTasks', {})
        self.patch(LNG, 'sysLanguage', 'en')
        restore.CryptRestoreTests.setUp(self)
        self.view = self.client()
        self.vault = self.view.getDriver(self.view.resolve('/vault')[0])
        self.vault.upload('/in/f', io.BytesIO(PAYLOAD), len(PAYLOAD))
        self.archive = self.backing / 'archive'
        self.outside = self.backing / 'outside'
        self.outside.mkdir()

    def crypt_mount(self, name, disk, key):
        (self.backing / 'archive').mkdir()
        self.mount(name, 'crypt', target_mount_id=disk, target_path='/archive',
                   encryption_key=key, encrypt_dir_names=self.encrypt_names)

    def check_protected(self, left, right, method):
        before = tree(self.backing)
        self.assertTrue(any(isinstance(value, bytes) and value != PAYLOAD for value in before.values()))
        for src, dst in ((left, right), (right, left)):
            with self.subTest(method=method, src=src, dst=dst):
                task = object.__new__(jobClient.JobTask)
                task.openlistClient, task.job = self.view, {"method": method}
                with self.assertRaisesRegex(Exception, "overlap|Cannot verify"):
                    task.validateJobPaths(src, [dst])
                self.assertEqual(6, self.job(src, dst, method))
                self.assertEqual(before, tree(self.backing))

    def check_outside(self, method):
        before = tree(self.archive)
        self.assertEqual(2, self.job('/vault/in/', '/disk/outside/', method))
        self.assertEqual(PAYLOAD, (self.outside / 'f').read_bytes())
        if method == 2:
            self.assertFalse(any(p.is_file() for p in self.archive.rglob('*')))
        else:
            self.assertEqual(before, tree(self.archive))


class EncryptedDirectoryNamesTests(_BackingFixture):
    encrypt_names = True

    def check_backing_and_child(self, method):
        self.check_protected("/vault/", "/disk/archive/", method)
        physical, = (p for p in self.archive.iterdir() if p.is_dir())
        self.assertNotEqual('in', physical.name)
        self.check_protected("/vault/in/", "/disk/archive/" + physical.name + "/", method)

    def test_mirror_protects_backing_root_and_child(self):
        self.check_backing_and_child(1)

    def test_move_protects_backing_root_and_child(self):
        self.check_backing_and_child(2)

    def test_copy_to_disjoint_directory(self):
        self.check_outside(0)

    def test_move_to_disjoint_directory(self):
        self.check_outside(2)


class PlainDirectoryNamesTests(_BackingFixture):
    encrypt_names = False

    def check_bind_alias(self, method):
        exposed = self.backing / 'exposed'
        exposed.mkdir()
        # Model the filesystem-relative paths from /proc/self/mountinfo without
        # creating host mounts. Job, storage driver, ciphertext and DB are real.
        mounts = [(exposed, b'8:1', Path('/volume/archive/in')),
                  (self.backing, b'8:1', Path('/volume')),
                  (Path('/'), b'0:1', Path('/'))]
        self.patch(localAccess, '_mount_locations', lambda: mounts)
        self.check_protected('/vault/in/', '/disk/exposed/', method)
        self.assertIs(self.view.movePathsOverlap('/vault/in/', '/disk/outside/'), False)
        self.assertFalse(self.view.pathsOverlap('/vault/in/', '/disk/outside/'))
        self.check_outside(method)

    def test_mirror_protects_bind_alias_of_ciphertext_subdirectory(self):
        self.check_bind_alias(1)

    def test_move_protects_bind_alias_of_ciphertext_subdirectory(self):
        self.check_bind_alias(2)

    def test_mirror_protects_different_directory_inside_raw_target(self):
        self.vault.mkdir('/out')
        self.check_protected("/vault/in/", "/disk/archive/out/", 1)

    def test_move_protects_different_directory_inside_raw_target(self):
        self.vault.mkdir("/out")
        self.check_protected("/vault/in/", "/disk/archive/out/", 2)

    def test_move_to_disjoint_directory(self):
        self.check_outside(2)

    def test_plain_file_is_not_the_parent_of_the_vault(self):
        (self.backing / 'f').write_bytes(PAYLOAD)
        for src, dst in (('/disk/f', '/vault/f'), ('/vault/f', '/disk/f')):
            with self.subTest(src=src):
                self.assertIs(self.view.movePathsOverlap(src, dst), False)

    def test_file_copy_from_disk_root_to_vault_round_trips(self):
        source = self.backing / 'f'
        source.write_bytes(PAYLOAD)
        info = self.terminal(self.view, self.view.copyFile('/disk', '/vault', 'f'))
        self.assertEqual(2, info['state'], info['error'])
        sink = io.BytesIO()
        self.vault.download('/f', sink)
        self.assertEqual(PAYLOAD, sink.getvalue())
        self.assertEqual(PAYLOAD, source.read_bytes())

    def test_unicode_directory_ancestor_follows_backing_filesystem(self):
        nfc, nfd = '\u00e9', 'e\u0301'
        self.vault.mkdir('/' + nfc + '/child')
        alternate = self.archive / nfd
        if not alternate.exists():
            self.vault.mkdir('/' + nfd)
        aliased = os.path.samefile(self.archive / nfc, alternate)
        self.vault.mkdir('/distinct')
        child = '/vault/' + nfc + '/child/'
        for parent, expected in (('/vault/' + nfd + '/', aliased), ('/vault/distinct/', False)):
            for src, dst in ((child, parent), (parent, child)):
                with self.subTest(src=src, dst=dst, aliased=aliased):
                    self.assertIs(self.view.movePathsOverlap(src, dst), expected)

    def test_move_checks_two_spellings_of_the_actual_ciphertext(self):
        nfc, nfd = '\u00e9', 'e\u0301'
        self.vault.upload('/' + nfc + '/f', io.BytesIO(PAYLOAD), len(PAYLOAD))
        if not (self.archive / nfd).exists():
            self.vault.mkdir('/' + nfd)
        aliased = os.path.samefile(self.archive / nfc, self.archive / nfd)
        before = tree(self.archive)
        status = self.job('/vault/' + nfc + '/', '/vault/' + nfd + '/', 2)
        if aliased:
            self.assertEqual(6, status)
            self.assertEqual(before, tree(self.archive))
        else:
            self.assertEqual(2, status)
            self.assertFalse(list((self.archive / nfc).glob('*')))
        sink = io.BytesIO()
        self.vault.download('/' + nfd + '/f', sink)
        self.assertEqual(PAYLOAD, sink.getvalue())


if __name__ == '__main__':
    unittest.main()
