import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from service.engine.taosyncClient import BuiltinClient
from service.storage.pathIdentity import mount_path_relation, mount_paths_overlap
from service.syncJob import jobClient
from test_backend_stage1 import build_move_task, register_move_target


class LocalPhysicalIdentityTests(unittest.TestCase):
    def test_modules_are_loaded_from_candidate(self):
        candidate = Path(__file__).resolve().parents[1]
        self.assertEqual(candidate, Path(jobClient.__file__).resolve().parents[2])
        import service.storage.pathIdentity as identity
        self.assertEqual(candidate, Path(identity.__file__).resolve().parents[2])

    def mounts(self, left_root, right_root):
        return {
            'left': {'name': 'left', 'id': 1, 'driverType': 'local', 'config': {'root_path': str(left_root)}},
            'right': {'name': 'right', 'id': 2, 'driverType': 'local', 'config': {'root_path': str(right_root)}},
        }

    def test_symlink_mount_aliases_and_ancestor_descendant_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'root'
            root.mkdir()
            (root / 'child').mkdir()
            alias = Path(temporary) / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            mounts = self.mounts(root, alias)
            self.assertTrue(mount_paths_overlap(mounts, '/left/', '/right/'))
            self.assertTrue(mount_paths_overlap(mounts, '/left/child', '/right/'))
            self.assertFalse(mount_paths_overlap(mounts, '/left/child', '/right/other'))

    def test_hardlinked_files_are_same_physical_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, second = root / 'first', root / 'second'
            first.write_text('content', encoding='utf-8')
            try:
                os.link(first, second)
            except (OSError, NotImplementedError):
                self.skipTest('hard links unavailable on this filesystem')
            mounts = self.mounts(root, root)
            self.assertTrue(mount_paths_overlap(mounts, '/left/first', '/right/second'))

    def test_uncreated_descendant_uses_existing_parent_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            alias = root / 'alias'
            alias.symlink_to(root, target_is_directory=True)
            mounts = self.mounts(root, alias)
            self.assertTrue(mount_paths_overlap(mounts, '/left/new/sub', '/right/new'))
            self.assertFalse(mount_paths_overlap(mounts, '/left/new-a', '/right/new-b'))

    def test_case_alias_only_overlaps_when_filesystem_resolves_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            actual = root / 'Name'
            actual.mkdir()
            alternate = root / 'name'
            mounts = self.mounts(root, root)
            expected = alternate.exists() and os.path.samefile(actual, alternate)
            self.assertEqual(expected, mount_paths_overlap(mounts, '/left/Name', '/right/name'))
            (actual / 'nested').mkdir()
            self.assertEqual(expected, mount_paths_overlap(mounts, '/left/Name', '/right/name/nested'))
            self.assertEqual(expected, mount_paths_overlap(mounts, '/left/Name', '/right/name/not-created'))

    def test_unicode_alias_only_overlaps_when_filesystem_resolves_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            composed = root / '\u00e9'
            composed.mkdir()
            decomposed_name = 'e\u0301'
            alternate = root / decomposed_name
            mounts = self.mounts(root, root)
            expected = alternate.exists() and os.path.samefile(composed, alternate)
            self.assertEqual(expected, mount_paths_overlap(
                mounts, '/left/\u00e9', '/right/' + decomposed_name))


class FinalizeMoveIdentityGuardTests(unittest.TestCase):
    def test_unknown_backing_remains_copyable_but_cannot_authorize_move(self):
        client = object.__new__(BuiltinClient)
        client.mounts = {row['name']: row for row in (
            dict(id=1, name='disk', driverType='local', config={'root_path': '/unused'}),
            dict(id=2, name='share', driverType='smb', config={'host':'fixture.invalid', 'share':'public'}),
            dict(id=3, name='vault', driverType='crypt', config={'target_mount_id':2, 'target_path':'/backup'}),
        )}
        for src, dst in [('/disk/f', '/share/f'), ('/share/f', '/disk/f'), ('/vault/f', '/disk/f'),
                         ('/missing/f', '/share/f')]:
            with self.subTest(src=src, dst=dst):
                self.assertIsNone(mount_path_relation(client.mounts, src, dst))
                self.assertIs(client.pathsOverlap(src, dst), False)
                with self.assertRaises(ValueError):
                    client.movePathsOverlap(src, dst)
        self.assertIs(client.movePathsOverlap('/vault/f', '/share/backup/f'), True)
        self.assertIs(client.movePathsOverlap('/vault/f', '/share/outside/f'), False)

    def test_remote_paths_are_only_comparable_in_a_shared_namespace(self):
        def check(kind, first, second, a='/in', b='/out'):
            mounts = [dict(id=i, name=name, driverType=kind, config=config)
                      for i, name, config in [(1, 'a', first), (2, 'b', second)]]
            return mount_path_relation(mounts, '/a'+a, '/b'+b)
        share = {'host': 'fixture.invalid', 'share': 'test'}
        self.assertIsNone(check('smb', share, {**share,'share':'alias'}))
        self.assertIsNone(check('smb', share, {**share,'username':'another'}))
        self.assertIs(check('smb', share, share), False)
        ftp = {'host':'fixture.invalid', 'username':'fixture'}
        self.assertIsNone(check('ftp', ftp, ftp, '/Docs', '/docs/file'))
        self.assertIsNone(check('ftp', ftp, dict(ftp, username='fixture ')))
        self.assertIsNone(check('sftp', ftp, dict(ftp, host='dns-alias.invalid')))
        self.assertIsNone(check('aliyun', {}, {}))
        self.assertIsNone(check('aliyun', {'drive_id': 'A'}, {'drive_id': 'B', 'api_url': 'https://other.invalid'}))
        self.assertIsNone(check('aliyun', {'drive_id': 'A', 'api_url': 'https://[2001:db8::1:8443]'},
                                {'drive_id': 'B', 'api_url': 'https://[2001:db8::1]:8443'}))
        self.assertIs(check('aliyun', {'drive_id': 'A'}, {'drive_id': 'B'}), False)

    def test_same_crypt_mount_unicode_alias_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            composed_name = chr(233)
            decomposed = 'e' + chr(769)
            composed = root / composed_name
            composed.mkdir()
            alternate = root / decomposed
            if not alternate.exists():
                alternate.mkdir()
            mount = dict(id=1, name='vault', driverType='crypt',
                         config={'target_mount_id': 2, 'target_path': '/', 'encrypt_dir_names': False})
            backing = dict(id=2, name='local', driverType='local', config={'root_path': temporary})
            client = object.__new__(BuiltinClient)
            client.mounts = {'vault': mount, 'local': backing}
            aliased = os.path.samefile(composed, alternate)
            relation = client.movePathsOverlap('/vault/' + composed_name + '/file',
                                               '/vault/' + decomposed + '/file')
            self.assertIs(relation, aliased)
            self.assertIs(client.movePathsOverlap('/vault/one/', '/vault/two/'), False)
            self.assertIs(client.movePathsOverlap('/vault/one/file', '/vault/one/file'), True)
            self.assertIs(client.movePathsOverlap('/vault/one/file', '/vault/one/other'), False)

    def test_final_check_rejects_a_newly_incomparable_target_after_content_verification(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/a:/b', 'method': 2})
        meta = {'is_dir': False, 'size': 4, 'sha256': 'b' * 64}
        for dst in ('/a/', '/b/'):
            register_move_target(task, '/src/', dst, 'f', 4, meta)
        task.openlistClient.isBuiltin = True
        task.openlistClient.fileInfo.return_value = meta
        task.openlistClient.movePathsOverlap.side_effect = [False, ValueError('unverified fixture')]
        task.deleteWithIdentityGuard = mock.Mock()
        task.finalizeMoves()
        task.deleteWithIdentityGuard.assert_not_called()
        self.assertEqual([7, 7], [row['status'] for row in task.finish])
        self.assertFalse(task.movedSourcePaths)

    def test_identity_checked_independently_for_each_target_before_delete(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1:/dst2', 'method': 2})
        task.sourceSnapshotIdentity = object()
        task.deleteWithIdentityGuard = lambda path, names, interval: task.openlistClient.deleteFile(path, names, interval)
        metadata = {'is_dir': False, 'size': 4, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/dst1/', 'f', 4, metadata)
        register_move_target(task, '/src/', '/dst2/', 'f', 4, metadata)
        task.openlistClient.isBuiltin = True
        task.openlistClient.movePathsOverlap = mock.Mock(return_value=False)
        task.openlistClient.fileInfo = mock.Mock(return_value={'is_dir': False, 'size': 4, 'sha256': 'a' * 64})
        task.openlistClient.deleteFile = mock.Mock()

        task.finalizeMoves()

        self.assertEqual([
            mock.call('/src/f', '/dst1/f'),
            mock.call('/src/f', '/dst2/f'),
        ], task.openlistClient.movePathsOverlap.call_args_list)
        task.openlistClient.deleteFile.assert_called_once()

    def test_identity_failure_retains_source_even_when_hashes_match(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst', 'method': 2})
        task.sourceSnapshotIdentity = object()
        task.deleteWithIdentityGuard = lambda path, names, interval: task.openlistClient.deleteFile(path, names, interval)
        metadata = {'is_dir': False, 'size': 4, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/dst/', 'f', 4, metadata)
        task.openlistClient.isBuiltin = True
        task.openlistClient.movePathsOverlap = mock.Mock(return_value=True)
        task.openlistClient.fileInfo = mock.Mock(return_value={'is_dir': False, 'size': 4, 'sha256': 'a' * 64})
        task.openlistClient.deleteFile = mock.Mock()

        task.finalizeMoves()

        task.openlistClient.deleteFile.assert_not_called()
        self.assertEqual(7, task.finish[0]['status'])
        self.assertIn('physical object', task.finish[0]['errMsg'])


if __name__ == '__main__':
    unittest.main()
