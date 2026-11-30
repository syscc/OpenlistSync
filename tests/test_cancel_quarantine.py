"""Bounded builtin cancellation quarantine using isolated SQLite/local fixtures."""
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import sqlBase
from mapper import storageMapper
from service.engine import engineService
from service.engine.taosyncClient import BuiltinClient
from service.openlist import openlistService
from service.syncJob.jobClient import CopyItem
import service.syncJob.jobClient as job_client_module


class CancelQuarantineTests(unittest.TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parents[1]
        self.assertEqual(repo / 'tests' / 'test_cancel_quarantine.py', Path(__file__).resolve())
        self.assertEqual(repo / 'service' / 'syncJob' / 'jobClient.py',
                         Path(job_client_module.__file__).resolve())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = root / 'fixture.sqlite'
        self.source, self.target = root / 'source', root / 'target'
        self.source.mkdir()
        self.target.mkdir()
        (self.source / 'file').write_bytes(b'preserve-source')
        patch = mock.patch.object(sqlBase, 'getConfig', return_value={'db': {'dbname': str(self.db)}})
        patch.start()
        self.addCleanup(patch.stop)
        for key in ('clientList', 'engineLocks', 'copyLimiters', 'activeRuns',
                    'quarantinedEngines', 'builtinTasks'):
            patch = mock.patch.object(engineService, key, {})
            patch.start()
            self.addCleanup(patch.stop)
        with sqlite3.connect(self.db) as conn:
            conn.executescript('''
                create table list(id integer primary key, remark, url, userName, token,
                    engineType text, systemKey text, protected integer, copyConcurrency integer default 5);
                insert into list values(42,'fixture','','','', 'builtin','builtin',1,5);
                create table storage_mount(id integer primary key, engineId, name, config, driverType,
                    enabled integer default 1, authVersion integer default 1, createTime integer default 1,
                    copyConcurrency integer default 5);
            ''')
            conn.execute('insert into storage_mount(id,engineId,name,config,driverType) values(1,42,?,?,?)',
                         ('S', json.dumps({'root_path': str(self.source)}), 'local'))
            conn.execute('insert into storage_mount(id,engineId,name,config,driverType) values(2,42,?,?,?)',
                         ('T', json.dumps({'root_path': str(self.target)}), 'local'))
        self.client = openlistService.getClientById(42)
        self.assertIsInstance(self.client, BuiltinClient)

    def test_timeout_fails_job_quarantines_engine_then_releases_on_real_completion(self):
        entered, resume = threading.Event(), threading.Event()
        driver = self.client.mounts['T']['driver']
        original_upload = driver.upload

        def blocked_upload(*args, **kwargs):
            entered.set()
            if not resume.wait(5):
                raise TimeoutError('test gate timeout')
            # Emulate a driver call which could not be interrupted by cancel.
            kwargs.pop('cancel', None)
            return original_upload(*args, **kwargs)

        with mock.patch.object(driver, 'upload', side_effect=blocked_upload):
            task_id = self.client.copyFile('/S', '/T', 'file')
            self.assertTrue(entered.wait(2))
            class Job:
                breakFlag = True
                lastWatching = 0
                scanFailed = False
                openlistClient = self.client
                taskId = 1
                doing = {1: None}
                def copyHook(self, *args, **kwargs):
                    self.recorded = (args, kwargs)
                def checkpointSourceFile(self, *args):
                    self.checkpointed = True
            item = CopyItem('/S/', '/T/', 'file', 15, 0, Job())
            item.openlistTaskId = task_id
            worker = self.client._task(task_id)
            permit = self.client.copyLimiterForPath('/T')
            self.assertTrue(permit.tryAcquire())
            item.heldPermits.append(permit)
            with mock.patch('service.syncJob.jobClient._BUILTIN_CANCEL_WAIT_TIMEOUT', 0.02), \
                    mock.patch('service.syncJob.jobClient.G', return_value='sync_cancel_unconfirmed'):
                item.checkAndGetStatus()
            self.assertEqual(7, item.status)
            self.assertIn('unconfirmed', item.errMsg)
            self.assertTrue(engineService.activeRuns.get(42))
            self.assertTrue(engineService.quarantinedEngines.get(42))
            self.assertEqual([], item.heldPermits)
            self.assertEqual(1, permit.active)
            _, other = engineService.acquireJobView(43, lambda _: object())
            engineService.releaseJobView(other)
            with self.assertRaisesRegex(ValueError, 'quarantined'):
                engineService.acquireJobView(42, lambda _: self.client)
            with self.assertRaisesRegex(ValueError, 'quarantined'):
                engineService.acquireCloudClient(42)
            with self.assertRaisesRegex(ValueError, 'quarantined'):
                self.client.copyFile('/S', '/T', 'file')
            self.assertTrue((self.source / 'file').exists())
            self.assertFalse((self.target / 'file').exists())
            item.doingKey = 1
            item.jobTask.doing[1] = item
            item.endIt()
            self.assertEqual(7, item.jobTask.recorded[0][5])
            self.assertIn('unconfirmed', item.jobTask.recorded[1]['errMsg'])
            self.assertFalse(hasattr(item.jobTask, 'checkpointed'))
            resume.set()
            self.assertTrue(worker.finished.wait(3))
            self.assertEqual(4, worker.info()['state'])
            self.assertNotIn(task_id, self.client.tasks)
            self.assertEqual(0, permit.active)
            self.assertEqual({}, engineService.quarantinedEngines)
            self.assertEqual({}, engineService.activeRuns)
            _, lease = engineService.acquireJobView(42, lambda _: self.client)
            engineService.releaseJobView(lease)
            self.assertTrue((self.source / 'file').exists())

    def test_completion_racing_timeout_does_not_quarantine_finished_task(self):
        # A real task's per-task lock serializes terminal state and quarantine admission.
        from service.engine.taosyncClient import _CopyTask
        real = _CopyTask(self.client, '/S/file', '/T/file')
        real.state = 2
        real.finished.set()
        self.assertFalse(real.retainEngineLeaseUntilFinished([]))
        self.assertEqual({}, engineService.quarantinedEngines)


if __name__ == '__main__':
    unittest.main()
