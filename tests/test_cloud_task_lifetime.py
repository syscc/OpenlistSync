"""Async cloud task lifetime tests using an isolated SQLite-backed fake driver."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from service.engine import engineService
from service.engine.taosyncClient import BuiltinClient


class FakeAliyunDriver:
    supports_native_move = True

    def __init__(self, db, entered=None, resume=None):
        self.db = db
        self.entered = entered
        self.resume = resume
        with sqlite3.connect(db) as conn:
            conn.execute('create table if not exists files(path text primary key, body blob)')

    def can_move_to(self, other):
        return self is other

    def move_to(self, source, destination_driver, destination, progress, cancel):
        if self.entered:
            self.entered.set()
            if not self.resume.wait(5):
                raise TimeoutError('fake move gate timed out')
        if cancel.is_set():
            from service.storage.drivers.base import TransferCancelled
            raise TransferCancelled()
        with sqlite3.connect(self.db) as conn:
            row = conn.execute('select body from files where path=?', (source,)).fetchone()
            if row is None:
                raise FileNotFoundError(source)
            conn.execute('insert or replace into files(path, body) values(?, ?)', (destination, row[0]))
            conn.execute('delete from files where path=?', (source,))
        progress(1)


def make_client(driver, engine_id=7141):
    client = object.__new__(BuiltinClient)
    client.openlistId = engine_id
    client.mount_revision = object()
    client.user = 'test'
    client.waitGate = None
    client.mounts = {'cloud': {'id': 1, 'name': 'cloud', 'driverType': 'aliyun', 'driver': driver,
                               'config': {}}}
    client.mounts_by_id = {1: client.mounts['cloud']}
    client.entry_cache = {}
    client.entry_cache_lock = threading.Lock()
    client.cache_revision = 0
    client.cache_views = __import__('weakref').WeakSet([client])
    client.views_lock = threading.Lock()
    client.scan_states = {}
    client.tasks, client.tasks_lock = engineService.getBuiltinTaskRegistry(engine_id)
    return client


class CloudTaskLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / 'fake-cloud.sqlite')
        with sqlite3.connect(self.db) as conn:
            conn.execute('create table files(path text primary key, body blob)')
        for key in ('builtinTasks', 'clientList', 'engineLocks', 'activeRuns'):
            patcher = mock.patch.object(engineService, key, {})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.driver = FakeAliyunDriver(self.db)
        self.client = make_client(self.driver)
        self.lookup = mock.patch.object(engineService, 'getClientById', return_value=self.client)
        self.lookup.start()
        self.addCleanup(self.lookup.stop)
        with sqlite3.connect(self.db) as conn:
            conn.execute('insert into files values(?, ?)', ('/before.txt', b'payload'))

    def test_rename_keeps_result_retrievable_after_mount_client_invalidation(self):
        task_id = self.client.renameFile('/cloud/before.txt', 'after.txt')
        engineService.invalidateClient(self.client.openlistId)
        self.client.waitTask(task_id, 5)
        replacement = make_client(self.driver)
        self.assertEqual(2, replacement.taskInfo(task_id)['state'])
        self.assertEqual({}, engineService.activeRuns)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual((b'payload',), conn.execute('select body from files where path=?',
                                                         ('/after.txt',)).fetchone())
        replacement.copyTaskDelete(task_id)
        with self.assertRaises(FileNotFoundError):
            replacement.taskInfo(task_id)

    def test_move_holds_lease_and_blocks_mount_changes_until_terminal(self):
        entered, resume = threading.Event(), threading.Event()
        gated = FakeAliyunDriver(self.db, entered, resume)
        self.client.mounts['cloud']['driver'] = gated
        task_id = self.client.relocateFile('/cloud/before.txt', '/cloud/moved.txt')
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(1, engineService.activeRuns[self.client.openlistId])
            from service.storage import storageService
            with mock.patch.object(storageService.storageMapper, 'getMountById',
                                   return_value={'engineId': self.client.openlistId}), \
                    mock.patch.object(storageService.storageMapper, 'updateMount') as update:
                with self.assertRaisesRegex(ValueError, 'running job'):
                    storageService.updateMount({'id': 1, 'enabled': 0})
                update.assert_not_called()
            # Token renewal is not topology: keep the mapper's authVersion/drive CAS.
            with mock.patch.object(storageService.storageMapper, 'updateMountTokens', return_value=True) as rotate:
                self.assertTrue(storageService.updateMountConfig(1, 1, {'expires_at': 12}))
                rotate.assert_called_once_with(1, 1, {'expires_at': 12}, expectedTokens=None)
        finally:
            resume.set()
        self.client.waitTask(task_id, 5)
        self.assertEqual(2, self.client.taskInfo(task_id)['state'])
        self.assertEqual({}, engineService.activeRuns)

    def test_start_failure_and_invalid_mount_release_exactly_once(self):
        with mock.patch('service.engine.taosyncClient.threading.Thread.start',
                        side_effect=RuntimeError('start failed')):
            with self.assertRaisesRegex(RuntimeError, 'start failed'):
                self.client.renameFile('/cloud/before.txt', 'broken.txt')
        self.assertEqual({}, engineService.activeRuns)
        self.client.mounts['cloud']['driver'] = None
        with self.assertRaises(RuntimeError):
            self.client.renameFile('/cloud/before.txt', 'unavailable.txt')
        self.assertEqual({}, engineService.activeRuns)

    def test_cancelled_task_releases_lease_and_remains_queryable(self):
        entered, resume = threading.Event(), threading.Event()
        gated = FakeAliyunDriver(self.db, entered, resume)
        self.client.mounts['cloud']['driver'] = gated
        task_id = self.client.renameFile('/cloud/before.txt', 'cancelled.txt')
        self.assertTrue(entered.wait(5))
        self.client.copyTaskCancel(task_id)
        resume.set()
        self.client.waitTask(task_id, 5)
        self.assertEqual(4, self.client.taskInfo(task_id)['state'])
        self.assertEqual({}, engineService.activeRuns)


if __name__ == '__main__':
    unittest.main()
