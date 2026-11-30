"""Engine adapter contracts: isolated SQLite, temporary local mounts, no network."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

from pathspec import PathSpec

from common import sqlBase
from mapper import openlistMapper, storageMapper
from service.engine import engineService
from service.engine.taosyncClient import BuiltinClient
from service.openlist import openlistService
from service.storage.drivers.base import RAPID_UPLOAD, TransferCancelled


class EngineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'test.sqlite'
        patch = mock.patch.object(sqlBase, 'getConfig', return_value={'db': {'dbname': str(self.db)}})
        patch.start()
        self.addCleanup(patch.stop)
        for key in ('clientList', 'engineLocks', 'copyLimiters'):
            patch = mock.patch.object(engineService, key, {})
            patch.start()
            self.addCleanup(patch.stop)
        with sqlite3.connect(self.db) as conn:
            conn.executescript('''
                create table list(id integer primary key autoincrement, remark, url, userName, token,
                    engineType text not null default 'openlist', systemKey text, protected integer not null default 0,
                    copyConcurrency integer not null default 5);
                insert into list(id,remark,url,engineType,systemKey,protected) values
                    (19,'Builtin','','builtin','builtin',1);
                insert into list(id,remark,url,token) values
                    (22,'Remote','http://example.invalid','private-placeholder');
                create table storage_mount(id integer primary key, engineId, name, config, driverType,
                    enabled integer default 1, authVersion integer default 1, createTime integer default 1,
                    copyConcurrency integer default 5);
                create table job(id integer primary key, openlistId integer);
                create table job_source_snapshot(jobId integer, path text);
                create table job_source_snapshot_meta(jobId integer primary key);
            ''')
            for idx, (name, root) in enumerate([('S', 'source'), ('T', 'target'), ('A', 'source')], 1):
                path = self.root / root
                path.mkdir(exist_ok=True)
                conn.execute('insert into storage_mount(id,engineId,name,config,driverType) values(?,19,?,?,?)',
                             (idx, name, json.dumps({'root_path': str(path)}), 'local'))

    def client(self):
        client = openlistService.getClientById('19')
        self.assertIsInstance(client, BuiltinClient)
        self.assertEqual(19, client.openlistId)
        return client

    def test_dispatch_excludes_secrets_and_protects_system_row(self):
        with mock.patch.object(engineService, 'OpenListClient') as external:
            self.assertIs(openlistService.getClientById('22'), external.return_value)
            self.assertIs(openlistService.getClientById(22), external.return_value)
            self.client()
            external.assert_called_once_with('http://example.invalid', 'private-placeholder', 22)
        for invalid in (True, 19.25, -1, '1e2', 2**63):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                openlistService.getClientById(invalid)
        with sqlite3.connect(self.db) as conn:
            conn.execute("update list set url='http://example-user@example.invalid/base?test-query=fixture' where id=22")
        rows = openlistService.getClientList()
        self.assertNotIn('token', rows[0])
        self.assertEqual('http://example.invalid/base', rows[1]['url'])
        self.assertEqual([22], [row['id'] for row in openlistMapper.getExternalOpenlistList()])
        for call in (lambda: openlistService.removeClient(19),
                     lambda: openlistService.updateClient({'id': 19, 'protected': False}),
                     lambda: engineService.updateCopyConcurrency(19, 4),
                     lambda: openlistMapper.updateOpenlist({'id': 19, 'remark': 'changed', 'url': 'x'}),
                     lambda: openlistMapper.getExternalOpenlistById(19),
                     lambda: openlistService.addClient({'engineType': 'builtin'})):
            with self.assertRaises(ValueError):
                call()
        row = openlistMapper.getOpenlistById(19)
        self.assertEqual(('builtin', 'builtin', 1, 'Builtin', 5), tuple(row[k] for k in
                         ('engineType', 'systemKey', 'protected', 'remark', 'copyConcurrency')))

    def test_atomic_external_update_and_active_limit(self):
        limiter = engineService.getCopyLimiter(22)
        self.assertTrue(limiter.tryAcquire())
        self.assertTrue(limiter.tryAcquire())
        openlistService.updateClient({'id': '22', 'copyConcurrency': '1'})
        self.assertEqual(1, openlistMapper.getOpenlistById(22)['copyConcurrency'])
        self.assertFalse(limiter.tryAcquire())
        limiter.release()
        self.assertFalse(limiter.tryAcquire())
        limiter.release()
        self.assertTrue(limiter.tryAcquire())
        with mock.patch.object(openlistService, 'OpenListClient') as remote:
            remote.return_value.user = 'verified'
            with mock.patch.object(openlistMapper, 'updateOpenlist', side_effect=RuntimeError('conflict')):
                with self.assertRaises(RuntimeError):
                    openlistService.updateClient(dict(id=22, url='http://new.invalid', token='fake',
                                                      remark='new', copyConcurrency=4))
            self.assertNotIn(22, engineService.clientList)
            self.assertEqual(1, limiter.limit)
            openlistService.updateClient(dict(id=22, url='http://new.invalid/', token='fake',
                                              remark='new', copyConcurrency=4))
            self.assertIs(remote.return_value, openlistService.getClientById(22))
        self.assertEqual('http://new.invalid', openlistMapper.getOpenlistById(22)['url'])
        self.assertEqual(4, limiter.limit)
        openlistService.removeClient('22')
        self.assertEqual([], openlistMapper.getExternalOpenlistList())

    def test_external_identity_changes_require_idle_and_discard_old_snapshot(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute('insert into job values(101,22)')
            conn.execute("insert into job_source_snapshot values(101,'old')")
            conn.execute('insert into job_source_snapshot_meta values(101)')
        with mock.patch.object(openlistService, 'OpenListClient') as remote:
            remote.return_value.user = 'new-account'
            _, lease = engineService.acquireJobView(22, lambda _: object())
            change = dict(id=22, url='http://new.invalid', token='fixture', remark='test')
            try:
                for action in (lambda: openlistService.updateClient(change), lambda: openlistService.removeClient(22)):
                    with self.assertRaisesRegex(ValueError,'running job'):
                        action()
                openlistService.updateClient({'id':22,'copyConcurrency':9})
                remote.assert_not_called()
            finally:
                engineService.releaseJobView(lease)
            with sqlite3.connect(self.db) as conn:
                self.assertEqual(1, conn.execute('select count(*) from job_source_snapshot').fetchone()[0])
            openlistService.updateClient(change)
            with sqlite3.connect(self.db) as conn:
                for table in ('job_source_snapshot','job_source_snapshot_meta'):
                    self.assertEqual(0, conn.execute('select count(*) from ' + table).fetchone()[0])

    def test_mkdir_listing_metadata_and_no_extra_reads(self):
        client = self.client().forSync()
        (self.root / 'source' / 'folder').mkdir()
        path = self.root / 'source' / 'folder' / 'file'
        path.write_bytes(b'hello')
        openlistService.mkdir('19', '/T/picked')
        self.assertIn({'path': 'picked'}, openlistService.getChildPath(19, '/T'))
        driver = client.mounts['S']['driver']
        with mock.patch.object(driver, 'download', side_effect=AssertionError('no extra reads')):
            info = client.fileListDetailApi('/S/folder')['file']
            self.assertEqual(5, info['size'])
            self.assertIs(False, info['is_dir'])
            self.assertTrue(info['fingerprint'])
            self.assertEqual({}, info['contentHashes'])
            self.assertEqual(info, client.fileInfo('/S/folder/file'))
            self.assertTrue(client.fileInfo('/S/folder')['is_dir'])
            self.assertEqual({'folder/': {}}, client.fileListApi('/S/'))
            excluded = PathSpec.from_lines('gitwildmatch', ['/folder/file'])
            self.assertEqual({}, client.fileListDetailApi('/S/folder', spec=excluded, rootPath='/S'))
            with self.assertRaisesRegex(FileNotFoundError, '404'):
                client.fileInfo('/S/missing')
        path.write_bytes(b'changed')
        self.assertEqual(7, client.fileInfo('/S/folder/file')['size'])

    def test_async_copy_shared_tasks_and_path_identity(self):
        owner = self.client()
        client = owner.forSync()
        content = b'verified' * 250000
        (self.root / 'source' / 'file').write_bytes(content)
        self.assertTrue(client.pathsOverlap('/S/file', '/A/file'))
        self.assertFalse(client.pathsOverlap('/S/path', '/S/pathology'))
        task = client.copyFile('/S', '/T', 'file')
        owner.waitTask(task, 5)
        self.assertEqual(2, owner.taskInfo(task)['state'])
        self.assertIs(False, owner.taskInfo(task)['rapidUpload'])
        self.assertEqual(content, (self.root / 'target' / 'file').read_bytes())
        owner.copyTaskDelete(task)
        with self.assertRaises(FileNotFoundError):
            client.taskInfo(task)
        task = client.copyFile('/S', '/A', 'file')
        client.waitTask(task, 5)
        self.assertEqual(7, client.taskInfo(task)['state'])
        self.assertEqual(content, (self.root / 'source' / 'file').read_bytes())

    def test_copy_reports_only_confirmed_cloud_rapid_upload(self):
        client = self.client()
        (self.root / 'source' / 'file').write_bytes(b'content')
        client.mounts['T']['driverType'] = 'aliyun'
        with mock.patch.object(client.mounts['T']['driver'], 'upload', return_value=RAPID_UPLOAD):
            task = client.copyFile('/S', '/T', 'file')
            client.waitTask(task, 5)
            self.assertEqual(2, client.taskInfo(task)['state'])
            self.assertIs(True, client.taskInfo(task)['rapidUpload'])
        with mock.patch.object(client.mounts['T']['driver'], 'upload', side_effect=IOError('signed-query')):
            task = client.copyFile('/S', '/T', 'file')
            client.waitTask(task, 5)
            self.assertEqual(7, client.taskInfo(task)['state'])
            self.assertIs(False, client.taskInfo(task)['rapidUpload'])
            self.assertNotIn('signed-query', client.taskInfo(task)['error'])

    def test_digest_cancel_metadata_change_and_short_read(self):
        client = self.client().forSync()
        path = self.root / 'source' / 'file'
        content = b'content' * 300000
        path.write_bytes(content)
        self.assertEqual(hashlib.sha256(content).hexdigest(), client.contentDigest('/S/file'))
        driver = client.mounts['S']['driver']
        stop = threading.Event()
        def partial(_, sink, cancel):
            sink.write(content[:200])
            stop.set()
            sink.write(content[200:])
        with mock.patch.object(driver, 'download', side_effect=partial):
            with self.assertRaises(TransferCancelled):
                client.contentDigest('/S/file', stop)
        with mock.patch.object(driver, 'download') as download:
            with self.assertRaises(TransferCancelled):
                client.contentDigest('/S/file', lambda: True)
            download.assert_not_called()
            with self.assertRaisesRegex(IOError, 'changed'):
                client.contentDigest('/S/file')
        def changed(_, sink, cancel):
            sink.write(content)
            path.write_bytes(b'x' * len(content))
            os.utime(path, (100, 100))
        with mock.patch.object(driver, 'download', side_effect=changed):
            with self.assertRaisesRegex(IOError, 'changed'):
                client.contentDigest('/S/file')

    def test_rmdir_delegates_once_without_recursive_fallback(self):
        client = self.client()
        driver = client.mounts['T']['driver'] = mock.Mock(spec=['delete'])
        self.assertFalse(client.rmdirIfEmpty('/T/nested'))
        for answer in (False, None, 1, True):
            driver = client.mounts['T']['driver'] = mock.Mock(spec=['rmdir_if_empty', 'delete'])
            driver.rmdir_if_empty.return_value = answer
            self.assertIs(answer is True, client.rmdirIfEmpty('/T/nested'))
            driver.rmdir_if_empty.assert_called_once_with('/nested')
            driver.delete.assert_not_called()
        for root in ('/', '/T/', '/T/.', '/T/nested/..'):
            with self.assertRaises(ValueError):
                client.rmdirIfEmpty(root)
        driver.rmdir_if_empty.assert_called_once_with('/nested')

    def test_mkdir_patches_the_relevant_listing_across_run_views(self):
        client = self.client()
        scanner = client.forSync()
        writer = client.forSync()
        writer.mkdir('/T/unchanged')
        writer.mkdir('/T/changed')
        scanner.fileListApi('/T/unchanged')
        scanner.fileListApi('/T/changed')
        with mock.patch.object(scanner.mounts['T']['driver'], 'list', wraps=scanner.mounts['T']['driver'].list) as listing:
            writer.mkdir('/T/changed/new')
            self.assertEqual({}, scanner.fileListApi('/T/unchanged', useCache=1))
            listing.assert_not_called()
            self.assertEqual({'new/': {}}, scanner.fileListApi('/T/changed', useCache=1))
            listing.assert_not_called()
            self.assertEqual({'new/': {}}, scanner.fileListApi('/T/changed', useCache=0))
            listing.assert_called_once()

    def test_physical_mount_alias_cache_invalidated(self):
        view = self.client().forSync()
        self.assertEqual({}, view.fileListApi('/A'))
        self.client().mkdir('/S/name')
        self.assertIn('name/', view.fileListApi('/A', useCache=1))

    def test_browse_and_task_creation_reject_media_builtin_before_side_effects(self):
        from service.mediaScraping import mediaScrapingService as media
        request = {'config': {'defaultOpenlistId': 19}, 'path': '/'}
        with mock.patch.object(openlistService, 'getClientById') as client, \
                mock.patch.object(media.mediaScrapingMapper, 'addTask') as insert:
            for operation in (media.browsePath, media.startRunTask):
                with self.assertRaisesRegex(ValueError, 'external OpenList'):
                    operation(request)
            client.assert_not_called()
            insert.assert_not_called()

    def test_cancel_failed_task_and_retry_with_same_id(self):
        client = self.client().forSync()
        client.mkdir('/S/child')
        (self.root / 'source' / 'file').write_bytes(b'file')
        started = threading.Event()
        def pending(*args, cancel, **kwargs):
            started.set()
            if not cancel.wait(2):
                raise AssertionError('cancel did not reach driver')
            raise TransferCancelled()
        with mock.patch.object(client.mounts['S']['driver'], 'copy', side_effect=pending):
            task = client.copyFile('/S', '/S/child', 'file')
            self.assertTrue(started.wait(2))
            client.copyTaskCancel(task)
            client.waitTask(task, 3)
            self.assertEqual(4, client.taskInfo(task)['state'])
        client.copyTaskRetry(task)
        client.waitTask(task, 3)
        self.assertEqual(2, client.taskInfo(task)['state'])
        self.assertEqual(b'file', (self.root / 'source' / 'child' / 'file').read_bytes())

    def test_add_external_and_reject_invalid_concurrency_without_writes(self):
        with mock.patch.object(openlistService, 'OpenListClient') as remote:
            remote.return_value.user = 'verified'
            fields = {'url': 'http://example.invalid/new/', 'remark': None, 'token': 'fake'}
            for value in (False, 0, -1, 101, 1.5):
                with self.assertRaises(ValueError):
                    openlistService.addClient({**fields, 'copyConcurrency': value})
            remote.assert_not_called()
            openlistService.addClient({**fields, 'copyConcurrency': '3'})
        rows = openlistMapper.getExternalOpenlistList()
        self.assertEqual(2, len(rows))
        self.assertEqual('verified', rows[-1]['userName'])
        self.assertEqual(3, rows[-1]['copyConcurrency'])
        self.assertEqual('http://example.invalid/new', rows[-1]['url'])

    def test_per_target_mount_limiter(self):
        client = self.client()
        limiter = client.copyLimiterForPath('/T')
        self.assertIs(limiter, client.forSync().copyLimiterForPath('/T/subdir'))
        self.assertIsNot(limiter, client.copyLimiterForPath('/S'))
        engineService.updateMountCopyConcurrency(2, 1, lambda: storageMapper.updateCopyConcurrency(2, 1))
        self.assertTrue(limiter.tryAcquire())
        self.assertFalse(limiter.tryAcquire())
        self.assertEqual(1, storageMapper.getMountById(2)['copyConcurrency'])

    def test_application_factory_and_external_route_without_storage_extras(self):
        source = textwrap.dedent('''
            import sys
            from unittest import mock
            for module in ('paramiko', 'smbclient', 'cryptography'):
                sys.modules[module] = None
            from common.httpApp import make_app
            app = make_app({'passwdStr': 'ephemeral'}, '.')
            from service.storage.factory import getDriverTypes
            assert getDriverTypes() == ['local']
            from service.openlist import openlistService
            from service.engine import engineService
            with mock.patch.object(engineService.openlistMapper, 'getOpenlistById', return_value={
                    'engineType': 'openlist', 'url': 'http://example.invalid', 'token': 'fake'}), \\
                    mock.patch.object(engineService.OpenListClient, 'getUser'):
                assert openlistService.getClientById(77).openlistId == 77
        ''')
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        result = subprocess.run([sys.executable, '-c', source], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr)
