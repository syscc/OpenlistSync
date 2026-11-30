"""Move must not delete one physical object through a second driver alias."""
import json
from pathlib import Path
from unittest import mock

from mapper import jobMapper
from service.engine import engineService
from service.engine.taosyncClient import BuiltinClient
from service.storage import factory
from service.storage.drivers.local import LocalDriver
from service.syncJob import jobClient
from test_backend_stage2 import TemporaryDatabaseTest


class CrossDriverMoveTests(TemporaryDatabaseTest):
    payload = b'preserve these bytes\x00\xff'

    def setUp(self):
        super().setUp()
        self.shared = Path(self.temp_dir.name) / 'shared'
        self.other = Path(self.temp_dir.name) / 'other'
        for root in (self.shared, self.other):
            root.mkdir()
        self.source = self.shared / 'payload.bin'
        self.source.write_bytes(self.payload)
        with self.connect() as db:
            self.engine, = db.execute('select id from list where protected=1').fetchone()
            for name, kind, config in (
                ('local', 'local', {'root_path': str(self.shared)}),
                ('independent', 'local', {'root_path': str(self.other)}),
                ('smb', 'smb', {'host': 'fixture.invalid', 'share': 'shared', 'root_path': '/'}),
            ):
                db.execute('insert into storage_mount(engineId,name,driverType,config) values(?,?,?,?)',
                           (self.engine, name, kind, json.dumps(config)))
        create_driver = factory.createDriver

        def make_driver(kind, config, **kwargs):
            # SMB protocol substitute whose storage is the same temporary local object.
            if kind == 'smb':
                return LocalDriver({'root_path': str(self.shared)})
            return create_driver(kind, config, **kwargs)

        for attr in ('clientList', 'builtinTasks', 'engineLocks', 'copyLimiters', 'activeRuns', 'quarantinedEngines'):
            self.patch(engineService, attr, {})
        self.patch(factory, 'createDriver', side_effect=make_driver)
        self.patch(jobClient.taskService.refreshService, 'refresh_after_task')
        self.deleted = self.patch(BuiltinClient, 'deleteFile', autospec=True, side_effect=BuiltinClient.deleteFile)

    def patch(self, obj, name, *args, **kwargs):
        patch = mock.patch.object(obj, name, *args, **kwargs)
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def run_job(self, source, destinations, *, method=2, retry=False):
        with self.connect() as db:
            db.execute("insert into job(id,openlistId,srcPath,dstPath,method,isCron,scanIntervalS,scanIntervalT) "
                       "values(1,?,?,?,?,2,0,0)", (self.engine, source, destinations, method))
            if retry:
                db.execute('insert into job_task(id,jobId,status) values(11,1,3)')
                db.execute("insert into job_task_item(id,taskId,srcPath,dstPath,fileName,fileSize,type,status,isPath) "
                           "values(12,11,?,?,'payload.bin',?,2,7,0)", (source, destinations, len(self.payload)))
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        if retry:
            accepted = owner.retryFiles(jobMapper.getFailedJobTaskItems(11, 12))
            self.assertEqual(1, accepted['count'])
        else:
            self.assertTrue(owner.doJob())
        self.assertTrue(owner.runLock.acquire(timeout=15), 'job did not finalize')
        owner.runLock.release()
        with self.connect() as db:
            task_id, status = db.execute('select id,status from job_task order by id desc limit 1').fetchone()
            statuses = db.execute('select status from job_task_item where taskId=?', (task_id,)).fetchall()
        return status, [row[0] for row in statuses]

    def assert_retained(self, status, rows):
        with self.subTest(contract='source bytes'):
            self.assertTrue(self.source.is_file())
            self.assertEqual(self.payload, self.source.read_bytes())
        with self.subTest(contract='no deletion'):
            self.deleted.assert_not_called()
        with self.subTest(contract='failed run'):
            self.assertIn(status, (3, 6))
            self.assertEqual({7}, set(rows))

    def test_aliased_smb_target_blocks_multitarget_local_move(self):
        independent = self.other / 'payload.bin'
        self.assert_retained(*self.run_job('/local/', '/independent/:/smb/'))
        self.assertFalse(independent.exists(), 'the earlier target must not be written before preflight finishes')

    def test_aliased_smb_retry_cannot_delete_the_only_file(self):
        self.patch(BuiltinClient, 'copyFile', return_value=None)
        self.assert_retained(*self.run_job('/smb/', '/local/', retry=True))
        with self.connect() as db:
            self.assertEqual((7, 7), db.execute('select status,retryStatus from job_task_item where id=12').fetchone())

    def test_provably_distinct_local_copy_can_still_move(self):
        self.assertEqual((2, [2]), self.run_job('/local/', '/independent/'))
        self.assertFalse(self.source.exists())
        self.assertEqual(self.payload, (self.other / 'payload.bin').read_bytes())
        self.deleted.assert_called_once()

    def test_cross_driver_copy_still_writes_an_independent_destination(self):
        self.assertEqual((2, [2]), self.run_job('/smb/', '/independent/', method=0))
        self.assertEqual(self.payload, self.source.read_bytes())
        self.assertEqual(self.payload, (self.other / 'payload.bin').read_bytes())
        self.deleted.assert_not_called()
