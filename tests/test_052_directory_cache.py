import tempfile
import unittest
import sqlite3
import json
from pathlib import Path
from unittest.mock import patch

from common import sqlBase, sqlInit
from common.directoryCache import DirectoryCache
from mapper import storageMapper
from service.storage.storageService import _cacheDays


class DirectoryCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / 'cache.db')
        config = patch.object(sqlBase, 'getConfig', return_value={
            'db': {'dbname': self.db}, 'server': {'password': 'fixture'}})
        config.start()
        self.addCleanup(config.stop)
        # Initialize the real migration chain against an isolated database.
        with patch.object(sqlInit, 'getConfig', sqlBase.getConfig):
            sqlInit.init_sql()
        mid = storageMapper.addMount(dict(engineId=1, name='cloud', driverType='aliyun', config={}))
        self.mount = storageMapper.getMountById(mid)
        self.cache = DirectoryCache(persistent=True)

    def put(self, path, entries=(), **kwargs):
        self.cache.record(self.mount, path, list(entries), True, self.cache.revision, **kwargs)

    def test_default_expiry_survives_restart_and_delta_does_not_extend_ttl(self):
        with patch('common.directoryCache.time.time', return_value=100):
            self.put('/')
        self.cache = DirectoryCache(persistent=True)
        with patch('common.directoryCache.time.time', return_value=100 + 29 * 86400):
            self.cache.change(self.mount, '/new', 'file', 4)
            self.assertEqual(self.cache.read(self.mount, '/')[0]['size'], 4)
            self.assertIsNone(self.cache.read(self.mount, '/', source=True))
        with patch('common.directoryCache.time.time', return_value=100 + 30 * 86400):
            self.assertIsNone(self.cache.read(self.mount, '/'))

    def test_zero_permanent_and_stale_client_after_disable(self):
        mid = self.mount['id']
        storageMapper.updateCachePolicy(mid, 5, -1)
        with patch('common.directoryCache.time.time', return_value=1):
            self.put('/')
        self.assertEqual(self.cache.read(self.mount, '/'), [])
        storageMapper.updateCachePolicy(mid, 5, 0)
        disabled = storageMapper.getMountById(mid)
        self.cache.record(disabled, '/', [], True, self.cache.revision)
        self.assertIsNone(self.cache.read(disabled, '/'))
        storageMapper.updateCachePolicy(mid, 5, -1)
        self.put('/')  # The previous generation must not refill a re-enabled cache.
        self.cache.record(disabled, '/', [], True, self.cache.revision)
        self.mount = storageMapper.getMountById(mid)
        self.assertIsNone(self.cache.read(self.mount, '/'))
        self.put('/')
        self.assertEqual(self.cache.read(self.mount, '/'), [])

    def test_local_changes_preserve_siblings_and_reject_inflight_stale_listing(self):
        for path in ('/', '/a', '/a/b', '/ab'):
            self.put(path)
        revision = self.cache.revision
        self.cache.change(self.mount, '/a/b/c', 'directory')
        self.cache.record(self.mount, '/a/b', [], True, revision)
        self.assertEqual(self.cache.read(self.mount, '/a/b')[0]['name'], 'c')
        self.cache.change(self.mount, '/a', 'delete')
        self.assertIsNone(self.cache.read(self.mount, '/a/b'))
        self.assertEqual(self.cache.read(self.mount, '/ab'), [])
        self.assertEqual(self.cache.read(self.mount, '/'), [])

    def test_uncertain_nested_write_drops_only_possible_ancestor_listings(self):
        for path in ('/', '/a', '/a/b', '/a/b/new', '/ab'):
            self.put(path, [{'name': 'sibling', 'is_dir': True, 'size': None}])
        self.cache.change(self.mount, '/a/b/new/file', 'unknown')
        for path in ('/', '/a', '/a/b', '/a/b/new'):
            self.assertIsNone(self.cache.read(self.mount, path), path)
        self.assertIsNotNone(self.cache.read(self.mount, '/ab'))

    def test_mkdir_directory_change_patches_every_existing_ancestor(self):
        for path in ('/', '/a', '/a/b', '/ab'):
            self.put(path)
        self.cache.change(self.mount, '/a/b/new/deep', 'directory')
        self.assertEqual('new', self.cache.read(self.mount, '/a/b')[0]['name'])
        self.assertEqual('b', self.cache.read(self.mount, '/a')[0]['name'])
        self.assertEqual('a', self.cache.read(self.mount, '/')[0]['name'])
        self.assertEqual([], self.cache.read(self.mount, '/ab'))

    def test_folder_picker_patches_by_actual_cloud_parent(self):
        self.put('/a', identity=('drive', 'parent'))
        self.put('/b', identity=('other-drive', 'parent'))
        self.cache.cloudMkdir('drive', 'parent', 'new')
        self.assertEqual(self.cache.read(self.mount, '/a')[0]['name'], 'new')
        self.assertEqual(self.cache.read(self.mount, '/b'), [])

    def test_nested_cloud_alias_updates_only_the_matching_subtree(self):
        mid = storageMapper.addMount(dict(engineId=1, name='nested', driverType='aliyun',
                                          config={'root_folder_id': 'inside'}))
        nested = storageMapper.getMountById(mid)
        self.put('/Shows', identity=('drive', 'inside'))
        self.put('/Shows/Season', [{'name': 'ep1', 'is_dir': False, 'size': 5}])
        self.assertEqual(self.cache.cloudAliasPath(self.mount, '/Shows/Title', nested), '/Title')
        self.assertEqual(self.cache.cloudAliasPath(nested, '/Title', self.mount), '/Shows/Title')
        self.assertEqual(self.cache.cloudAliasPath(nested, '/', self.mount), '/Shows')
        self.assertIsNone(self.cache.cloudAliasPath(self.mount, '/Other', nested))
        self.cache.change(self.mount, self.cache.cloudAliasPath(nested, '/', self.mount), 'unknown')
        self.assertIsNone(self.cache.read(self.mount, '/Shows'))
        self.assertIsNone(self.cache.read(self.mount, '/Shows/Season'))

    def test_scan_token_ignores_unrelated_mounts_and_siblings_but_rejects_same_directory_races(self):
        other_id = storageMapper.addMount(dict(engineId=1, name='other', driverType='local', config={}))
        other = storageMapper.getMountById(other_id)
        self.put('/dir1')
        with self.cache.scan(other, '/src') as other_scan, self.cache.scan(self.mount, '/dir2') as sibling_scan, \
                self.cache.scan(self.mount, '/dir1') as target_scan:
            self.cache.change(self.mount, '/dir1/new', 'file', 9)
            self.cache.record(other, '/src', [{'name': 'a', 'is_dir': False, 'size': 1}], True, other_scan)
            self.cache.record(self.mount, '/dir2', [{'name': 'b', 'is_dir': False, 'size': 2}], True, sibling_scan)
            self.cache.record(self.mount, '/dir1', [], True, target_scan)
        self.assertEqual(self.cache.read(other, '/src')[0]['name'], 'a')
        self.assertEqual(self.cache.read(self.mount, '/dir2')[0]['name'], 'b')
        self.assertEqual(self.cache.read(self.mount, '/dir1')[0]['name'], 'new')

    def test_case_only_collision_invalidates_parent_instead_of_duplicating(self):
        self.put('/dir', [{'name': 'Report.txt', 'is_dir': False, 'size': 10}])
        self.cache.change(self.mount, '/dir/report.txt', 'file', 20)
        self.assertIsNone(self.cache.read(self.mount, '/dir'))

    def test_cloud_mkdir_invalidates_overlapping_crypt_view(self):
        crypt_id = storageMapper.addMount(dict(
            engineId=1, name='vault', driverType='crypt',
            config={'target_mount_id': self.mount['id'], 'target_path': '/a',
                    'encryption_key': 'fernet:v1:stub', 'encrypt_dir_names': False},
        ), target=self.mount)
        crypt = storageMapper.getMountById(crypt_id)
        self.put('/a', identity=('drive', 'parent'))
        self.cache.record(crypt, '/', [], True, self.cache.revision)
        self.cache.cloudMkdir('drive', 'parent', 'sub')
        self.assertEqual(self.cache.read(self.mount, '/a')[0]['name'], 'sub')
        self.assertIsNone(self.cache.read(crypt, '/'))

    def test_picker_mkdir_without_listed_raw_parent_only_invalidates_same_drive_crypt(self):
        cloud_id = storageMapper.addMount(dict(engineId=1, name='picker-cloud', driverType='aliyun',
                                               config={'api_url': 'https://openapi.alipan.com',
                                                       'drive_id': 'drive'}))
        cloud_mount = storageMapper.getMountById(cloud_id)
        crypt_id = storageMapper.addMount(dict(
            engineId=1, name='vault', driverType='crypt',
            config={'target_mount_id': cloud_id, 'target_path': '/secret',
                    'encryption_key': 'fernet:v1:stub', 'encrypt_dir_names': False},
        ), target=cloud_mount)
        other_id = storageMapper.addMount(dict(engineId=1, name='other', driverType='aliyun',
                                               config={'api_url': 'https://other.example', 'drive_id': 'drive'}))
        other_crypt_id = storageMapper.addMount(dict(
            engineId=1, name='other-vault', driverType='crypt',
            config={'target_mount_id': other_id, 'target_path': '/secret',
                    'encryption_key': 'fernet:v1:stub', 'encrypt_dir_names': False},
        ), target=storageMapper.getMountById(other_id))
        crypt, other_crypt = storageMapper.getMountById(crypt_id), storageMapper.getMountById(other_crypt_id)
        self.cache.record(crypt, '/', [], True, self.cache.revision)
        self.cache.record(other_crypt, '/', [], True, self.cache.revision)
        self.cache.cloudMkdir(json.dumps(['https://openapi.alipan.com', 'drive']), 'unlisted', 'new')
        self.assertIsNone(self.cache.read(crypt, '/'))
        self.assertEqual([], self.cache.read(other_crypt, '/'))
        scope = json.dumps(['https://openapi.alipan.com', 'drive'])
        self.put('/alias', identity=(scope, 'parent'))
        self.cache.record(crypt, '/', [], True, self.cache.revision)
        self.cache.cloudMkdir(scope, 'parent', 'second')
        self.assertIsNone(self.cache.read(crypt, '/'))
        self.assertEqual([], self.cache.read(other_crypt, '/'))

    def test_recursive_listing_uses_current_identity_and_persists_verified_contents(self):
        from service.engine.taosyncClient import BuiltinClient
        from service.storage.drivers.aliyun import AliyunDriveDriver
        driver = AliyunDriveDriver(dict(client_id='fixture', client_secret='fixture', refresh_token='fixture', drive_id='drive'))
        self.addCleanup(driver.session.close)
        folder = dict(name='child', type='folder', file_id='old')
        listings = {'root': [folder], 'old': [dict(name='old-file', type='file', file_id='f1')],
                    'replacement': [dict(name='current-file', type='file', file_id='f2')]}
        with patch('service.storage.factory.createDriver', return_value=driver), patch.object(driver, '_find_named', side_effect=lambda parent, name: [item for item in listings.get(parent, []) if item.get('name') == name]), patch.object(driver, '_list_id', side_effect=listings.__getitem__):
            run = BuiltinClient(1, self.cache).forSync()
            run._entries('/cloud')
            listings['root'] = [dict(folder, file_id='replacement')]
            self.assertEqual(run._entries('/cloud/child')[0]['name'], 'current-file')
            fresh = BuiltinClient(1, DirectoryCache(persistent=True)).forSync()
            self.assertEqual('current-file', fresh.listings.read(self.mount, '/child')[0]['name'])
            self.assertIsNotNone(fresh.listings.read(self.mount, '/'))
            self.assertEqual(fresh._entries('/cloud/child', useCache=1)[0]['name'], 'current-file')

    def test_policy_validation(self):
        for value in (0, -1, 30):
            self.assertEqual(_cacheDays(value), value)
        for value in (-2, 0.5, '0', True, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _cacheDays(value)

    def test_out_of_order_copy_callbacks_cannot_restore_old_size(self):
        from service.engine.taosyncClient import BuiltinClient, _CopyTask
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / 'a').write_bytes(b'a')
            (folder / 'b').write_bytes(b'bbbb')
            storageMapper.addMount(dict(engineId=1, name='local', driverType='local', config={'root_path': root}))
            client = BuiltinClient(1, self.cache)
            client.fileListApi('/local')
            callbacks = []
            with patch.object(client, '_listingChange', side_effect=lambda *args: callbacks.append(args)):
                for source in ('a', 'b'):
                    task = _CopyTask(client, '/local/' + source, '/local/destination')
                    task._run()
                    self.assertEqual(task.state, 2, task.error)
            self.assertEqual(len(callbacks), 2)
            client._listingChange(*callbacks[1])
            self.assertEqual(client.fileListApi('/local', useCache=1)['destination'], 4)
            client._listingChange(*callbacks[0])
            self.assertEqual((folder / 'destination').read_bytes(), b'bbbb')
            self.assertEqual(client.fileListApi('/local', useCache=1)['destination'], 4)

    def test_newer_scan_wins_and_browser_row_is_not_a_strict_scan(self):
        rows = [{'name': 'live', 'is_dir': False, 'size': 3}]
        with self.cache.scan(self.mount, '/') as old:
            with self.cache.scan(self.mount, '/') as new:
                self.cache.record(self.mount, '/', rows, False, new)
            self.cache.record(self.mount, '/', [], True, old)
        self.assertEqual(rows, self.cache.read(self.mount, '/'))
        self.assertIsNone(self.cache.read(self.mount, '/', strict=True))

    def test_uncertain_write_and_scan_epoch_cannot_repopulate(self):
        self.put('/lost')
        self.put('/elsewhere')
        with self.cache.scan(self.mount, '/lost') as token:
            self.cache.change(self.mount, '/lost/entry', 'unknown')
            self.cache.record(self.mount, '/lost', [], True, token)
        self.assertIsNone(self.cache.read(self.mount, '/lost'))
        self.assertEqual([], self.cache.read(self.mount, '/elsewhere'))
        with self.cache.scan(self.mount, '/') as old:
            storageMapper.updateCachePolicy(self.mount['id'], 5, 0)
            self.mount['cacheEpoch'] = storageMapper.updateCachePolicy(self.mount['id'], 5, 30)
            self.cache.record(self.mount, '/', [], True, old)
        self.assertIsNone(self.cache.read(self.mount, '/'))

    def test_cloud_write_cache_failure_never_masks_drive_commit(self):
        self.put('/', identity=('drive', 'root'))
        with patch.object(self.cache, 'change', side_effect=sqlite3.OperationalError('fixture')):
            self.cache.cloudMkdir('drive', 'root', 'committed')
        self.assertIsNone(self.cache.read(self.mount, '/'))

    def test_policy_edit_preserves_source_and_retry_evidence(self):
        from service.storage import storageService
        from service.engine import engineService
        mid = self.mount['id']
        with sqlite3.connect(self.db) as conn:
            conn.executescript("insert into job(id,openlistId) values(99,1);"
                               "insert into job_source_snapshot(jobId,path) values(99,'entry');"
                               "insert into job_task(id,jobId) values(42,99);"
                               "insert into job_task_item(taskId,deleteFingerprint) values(42,'original');")
        with patch.object(engineService, 'copyLimiters', {}), patch.object(engineService, 'clientList', {}):
            storageService.updateMount({'id': mid, 'cacheDays': -1, 'copyConcurrency': 2})
        with sqlite3.connect(self.db) as conn:
            self.assertEqual((2, -1), conn.execute('select copyConcurrency, cacheDays from storage_mount').fetchone())
            self.assertEqual(('entry',), conn.execute('select path from job_source_snapshot').fetchone())
            self.assertEqual(('original',), conn.execute('select deleteFingerprint from job_task_item').fetchone())


class CachedMirrorTests(unittest.TestCase):
    def test_stale_source_listing_cannot_authorize_removal(self):
        from test_mirror_cleanup import MirrorCleanupTests
        from service.engine import engineService
        fixture = MirrorCleanupTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with fixture.connect_db() as conn:
            conn.execute('update job set sourceMode=0, useCacheS=1, useCacheT=1')
            engine, = conn.execute('select openlistId from job').fetchone()
        owner = engineService.getClientById(engine)
        view = owner.forSync()
        self.assertNotIn('later', view.fileListApi('/source'))
        for root in (fixture.source, fixture.first, fixture.second):
            (root / 'later').write_bytes(b'present on every mount')
        with patch.object(view, 'checkWait', side_effect=AssertionError('cache hit must not wait')):
            self.assertNotIn('later', view.fileListApi('/source', 1, 15))
        self.assertIn('later', [entry['name'] for entry in owner._entries('/source', 0)])  # live browser
        (fixture.source / 'newer').touch()
        for root in (fixture.first, fixture.second):
            (root / 'newer').touch()
        # Persist a stale, strict sync listing to exercise the real mirror policy (not browser rejection).
        self.mount = owner.mounts['source']
        owner.listings.record(self.mount, '/', [{'name': 'anchor', 'is_dir': False, 'size': 8}], True,
                              owner.listings.revision)
        self.assertEqual(2, fixture.run_job())
        for root in (fixture.first, fixture.second):
            self.assertEqual(b'present on every mount', (root / 'later').read_bytes())
            self.assertTrue((root / 'newer').is_file())
