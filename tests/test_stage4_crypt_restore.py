"""Offline backup/restore through the real built-in mount and job services."""
import os
import secrets
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import config, sqlBase, sqlInit
from mapper import jobMapper
from service.engine import engineService, taosyncClient
from service.storage import storageService
from service.storage.drivers import local
from service.syncJob import jobClient

try:
    from service.storage.drivers import crypt
except ImportError as exc:
    if (exc.name or '').split('.')[0] != 'cryptography':
        raise
    raise unittest.SkipTest('cryptography extras unavailable') from exc


LONG_NAME = 'archive-' * 20 + '.bin'
MULTICHUNK = bytes(range(256)) * 512 + b'end'


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}


class CryptRestoreTests(unittest.TestCase):
    def setUp(self):
        candidate = Path(__file__).resolve().parents[1]
        for module in (config, jobClient, storageService, taosyncClient, crypt, local):
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(candidate), module.__name__)
        temp = tempfile.TemporaryDirectory(prefix='ols-crypt-restore-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.assertFalse(self.root.is_relative_to(candidate))
        run = self.root / 'run'
        (run / 'data').mkdir(parents=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(run)
        self.patch(config, 'sysConfig', {
            'db': {'dbname': str(run / 'data' / 'fixture.sqlite')},
            'server': {'password': secrets.token_hex(20), 'passwdStr': secrets.token_hex(32)},
        })
        for attr in ('clientList', 'engineLocks', 'copyLimiters', 'activeRuns'):
            self.patch(engineService, attr, {})
        self.patch(jobClient, '_copyLimiters', {})
        # Do not run optional post-job webhook/refresh automation from the host environment.
        self.patch(jobClient.taskService.refreshService, 'refresh_after_task', lambda *args: None)
        sqlInit.init_sql()
        self.engine = sqlBase.fetch_first_val("select id from list where systemKey='builtin'")
        self.source = self.root / 'source'
        self.backing = self.root / 'backing'
        self.restore = self.root / 'restored'
        for path in (self.source, self.restore, self.backing):
            path.mkdir()
        self.mount('source', 'local', root_path=str(self.source))
        self.mount('restored', 'local', root_path=str(self.restore))
        self.disk = self.mount('disk', 'local', root_path=str(self.backing))
        self.key = secrets.token_urlsafe(32)
        self.crypt_mount('vault', self.disk, self.key)

    def patch(self, obj, attr, value):
        patcher = mock.patch.object(obj, attr, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def mount(self, name, driver, **settings):
        return storageService.addMount({'engineId': self.engine, 'name': name,
                                        'driverType': driver, 'config': settings})

    def crypt_mount(self, name, disk, key):
        self.mount(name, 'crypt', target_mount_id=disk, target_path='/',
                   encryption_key=key, encrypt_dir_names=True)

    def job(self, source, destination, method=0):
        job_id = sqlBase.execute_insert('insert into job(srcPath,dstPath,openlistId,method,isCron) '
                                        'values(?,?,?,?,2)', (source, destination, self.engine, method))
        owner = jobClient.JobClient(jobMapper.getJobById(job_id))
        self.assertTrue(owner.doJob())
        if not owner.runLock.acquire(timeout=15):
            owner.abortJob()
            self.assertTrue(owner.runLock.acquire(timeout=12), 'job did not stop after abort')
            owner.runLock.release()
            self.fail('job did not finish within 15 seconds')
        owner.runLock.release()
        self.assertFalse(owner.jobDoing)
        self.assertFalse(engineService.activeRuns)
        return sqlBase.fetch_first_val('select status from job_task where jobId=?', (job_id,))

    def client(self):
        client = engineService.getClientById(self.engine)
        self.assertIsInstance(client, taosyncClient.BuiltinClient)
        return client

    def test_nonrecursive_long_directory_removal_checks_backing_and_preserves_record(self):
        client = self.client()
        path = '/vault/' + 'long' * 40
        client.mkdir(path)
        physical, = (p for p in self.backing.iterdir() if p.is_dir())
        record, = self.backing.glob('tsb-n-*')
        (physical / 'untracked').write_bytes(b'keep')
        self.assertFalse(client.rmdirIfEmpty(path))
        self.assertTrue(record.is_file())
        self.assertEqual(b'keep', (physical / 'untracked').read_bytes())
        (physical / 'untracked').unlink()
        self.assertTrue(client.rmdirIfEmpty(path))
        self.assertEqual([], list(self.backing.iterdir()))

    def terminal(self, client, task):
        client.waitTask(task, 10)
        info = client.taskInfo(task)
        try:
            if info['state'] not in (2, 4, 7):
                client.copyTaskCancel(task)
                client.waitTask(task, 10)
                self.fail('copy did not reach a terminal state within 10 seconds')
            return info
        finally:
            client.copyTaskDelete(task)

    def seed(self, name, payload=MULTICHUNK):
        (self.source / name).write_bytes(payload)
        client = self.client()
        info = self.terminal(client, client.copyFile('/source', '/vault', name))
        self.assertEqual(2, info['state'], info['error'])

    def test_relocated_backup_restores_hidden_files_long_name_and_all_bytes(self):
        expected = {'.marker': b'hidden marker', '.history/' + LONG_NAME: MULTICHUNK,
                    'empty': b''}
        for path, data in expected.items():
            file = self.source / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        self.assertEqual(2, self.job('/source/', '/vault/'))
        self.assertEqual(expected, files(self.source))
        archive = files(self.backing)
        sidecar, = self.backing.rglob('tsb-n-*')
        long_data, = self.backing.rglob('tsb-2-*')
        self.assertEqual(sidecar.parent, long_data.parent)
        self.assertNotIn(LONG_NAME.encode(), sidecar.read_bytes())
        self.assertNotIn(MULTICHUNK[:256], long_data.read_bytes())
        for path in archive:
            self.assertFalse(set(Path(path).parts) & {'.marker', '.history', LONG_NAME, 'empty'})
        moved = self.root / 'migrated'
        shutil.copytree(self.backing, moved)
        self.backing.rename(self.root / 'offline-original')
        self.source.rename(self.root / 'offline-source')
        disk = self.mount('imported', 'local', root_path=str(moved))
        self.crypt_mount('reopened', disk, self.key)
        self.assertEqual(2, self.job('/reopened/', '/restored/'))
        self.assertEqual(expected, files(self.restore))
        self.assertEqual(archive, files(moved))

    def test_last_record_corruption_does_not_publish_partial_plaintext(self):
        name = 'partial.bin'
        self.seed(name)
        blob, = self.backing.iterdir()
        wire = blob.read_bytes()
        blob.write_bytes(wire[:-1] + bytes([wire[-1] ^ 1]))
        (self.restore / name).write_bytes(b'previous valid version')
        before = files(self.restore)
        client = self.client()
        info = self.terminal(client, client.copyFile('/vault', '/restored', name))
        self.assertEqual(7, info['state'], info)
        self.assertIn('InvalidBackupData', info['error'])
        self.assertEqual(before, files(self.restore))

    def test_wrong_key_mirror_fails_and_preserves_existing_files(self):
        self.seed('record.bin')
        self.crypt_mount('wrong', self.disk, secrets.token_urlsafe(32))
        (self.restore / 'record.bin').write_bytes(b'valid prior restore')
        before = files(self.restore)
        archive = files(self.backing)
        self.assertEqual(6, self.job('/wrong/', '/restored/', method=1))
        self.assertEqual(before, files(self.restore))
        self.assertEqual(archive, files(self.backing))

    def test_missing_sidecar_is_not_an_empty_source_for_mirror_cleanup(self):
        self.seed(LONG_NAME)
        # If the driver silently drops the unmapped file, the source won't appear
        # empty; a mirror would delete the previous restore instead of failing.
        self.seed('healthy.bin', b'healthy file alongside the missing record')
        sidecar, = self.backing.glob('tsb-n-*')
        sidecar.unlink()
        self.assertTrue(list(self.backing.glob('tsb-2-*')))
        (self.restore / LONG_NAME).write_bytes(b'last good restore')
        (self.restore / 'target-only').write_bytes(b'keep on incomplete scan')
        before, archive = files(self.restore), files(self.backing)
        self.assertEqual(6, self.job('/vault/', '/restored/', method=1))
        self.assertEqual(before, files(self.restore))
        self.assertEqual(archive, files(self.backing))

    def test_cancel_after_first_plaintext_write_preserves_valid_destination(self):
        name = 'cancel.bin'
        self.seed(name, MULTICHUNK * 16)
        (self.restore / name).write_bytes(b'last complete version')
        before, archive = files(self.restore), files(self.backing)
        client = self.client()
        target = client.getDriver(client.resolve('/restored')[0])
        upload = target.upload
        written, resume = threading.Event(), threading.Event()

        def gated_upload(path, source, size, progress, cancel):
            def after_write(fraction):
                progress(fraction)
                if 0 < fraction < 1 and not written.is_set():
                    written.set()
                    if not resume.wait(10):
                        raise TimeoutError('cancel gate not released')
            return upload(path, source, size, after_write, cancel)

        with mock.patch.object(target, 'upload', gated_upload):
            task = client.copyFile('/vault', '/restored', name)
            try:
                self.assertTrue(written.wait(8), 'did not write any authenticated plaintext')
                self.assertEqual(before[name], (self.restore / name).read_bytes())
            finally:
                client.copyTaskCancel(task)
                resume.set()
                info = self.terminal(client, task)
        self.assertEqual(4, info['state'], info)
        self.assertEqual(before, files(self.restore))
        self.assertEqual(archive, files(self.backing))
