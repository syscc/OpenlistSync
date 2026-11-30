"""Single-process mount/job coordination against a private SQLite database."""
import io
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from common import config, sqlInit
from mapper import storageMapper, jobMapper
from service.engine import engineService
from service.storage import storageService
from service.syncJob import jobClient


class MountJobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'stage4.db'
        self.patch(config, 'sysConfig', {'server': {'password': 'fixture-only', 'passwdStr': 'fixture-key'},
                                         'db': {'dbname': str(self.db)}})
        for key in ('clientList', 'engineLocks', 'activeRuns', 'copyLimiters'):
            self.patch(engineService, key, {})
        sqlInit.init_sql()
        sqlInit.init_sql()
        with sqlite3.connect(self.db) as conn:
            self.engine, = conn.execute('select id from list').fetchone()
            conn.executemany('insert into job(id,openlistId) values(?,?)', [(1,self.engine),(2,88)])
        self.mount = self.add('one')
        self.seedSnapshots()

    def patch(self, obj, attr, value):
        p = mock.patch.object(obj, attr, value)
        p.start()
        self.addCleanup(p.stop)

    def add(self, name):
        path = self.root / name
        path.mkdir(exist_ok=True)
        return storageService.addMount(dict(name=name, engineId=self.engine, driverType='local',
                                           config={'root_path': str(path)}))

    def view(self):
        return engineService.acquireJobView(self.engine, engineService.getClientById)

    def seedSnapshots(self):
        with sqlite3.connect(self.db) as conn:
            for job in [1,2]:
                conn.execute('insert or replace into job_source_snapshot_meta(jobId) values(?)', (job,))
                conn.execute("insert or replace into job_source_snapshot(jobId,path) values(?,'x')", (job,))

    def assertSnapshots(self, ids):
        with sqlite3.connect(self.db) as conn:
            for table in ('job_source_snapshot','job_source_snapshot_meta'):
                self.assertEqual(ids, [row[0] for row in conn.execute(f'select jobId from {table} order by jobId')])

    def test_view_first_blocks_edits_until_last_release_but_not_concurrency(self):
        view, lease = self.view()
        _, other = self.view()
        engineService.releaseJobView(other)
        try:
            for op in (lambda: self.add('new'), lambda: storageService.updateMount({'id':self.mount,'enabled':0}),
                       lambda: storageService.removeMount(self.mount)):
                with self.assertRaisesRegex(ValueError,'running job'):
                    op()
            storageService.updateMount({'id':self.mount, 'copyConcurrency':7})
            self.assertEqual(7, view.copyLimiterForPath('/one').limit)
            self.assertSnapshots([1,2])
            self.assertEqual([self.mount], [row['id'] for row in storageService.getMountList(self.engine)])
        finally:
            engineService.releaseJobView(lease)
        storageService.removeMount(self.mount)
        self.assertSnapshots([2])

    def test_write_first_view_waits_for_commit_and_sees_new_mount(self):
        engineService.getClientById(self.engine)  # cached old view
        before_commit, release, reader = threading.Event(), threading.Event(), threading.Event()
        invalidate = storageMapper._invalidateSnapshots
        def hold(conn, engine):
            before_commit.set()
            self.assertTrue(release.wait(3))
            invalidate(conn,engine)
        def acquire():
            reader.set()
            return self.view()
        with mock.patch.object(storageMapper, '_invalidateSnapshots', side_effect=hold), ThreadPoolExecutor(2) as pool:
            write = pool.submit(self.add, 'two')
            self.assertTrue(before_commit.wait(3))
            read = pool.submit(acquire)
            try:
                self.assertTrue(reader.wait(3))
                self.assertFalse(read.done())
            finally:
                release.set()
            write.result(timeout=3)
            view, lease = read.result(timeout=3)
            engineService.releaseJobView(lease)
            self.assertEqual({'one','two'}, set(view.mounts))
        self.assertSnapshots([2])

    def test_disabled_mount_visible_to_admin_but_not_jobs(self):
        storageService.updateMount({'id':self.mount, 'enabled':0})
        public, = storageService.getMountList(self.engine)
        self.assertEqual(0, public['enabled'])
        self.assertEqual({}, engineService.getClientById(self.engine).mounts)
        storageService.updateMount({'id':self.mount, 'enabled':1})
        self.assertIn('one', engineService.getClientById(self.engine).mounts)

    def test_token_rotation_cas_does_not_switch_existing_drive(self):
        if 'aliyun' not in storageService.getSupportedDrivers():
            self.skipTest('Aliyun extras unavailable')
        config = dict(client_id='mock-client', client_secret='mock-secret', refresh_token='mock-refresh',
                      drive_id='drive-a')
        mount = storageService.addMount(dict(engineId=self.engine,name='cloud',driverType='aliyun',config=config))
        _, lease = self.view()
        try:
            self.assertTrue(storageService.updateMountConfig(mount,1,{'access_token':'rotated'},
                                                            expectedTokens={'refresh_token':'mock-refresh'}) is True)
            for config, expected in (({'drive_id':'drive-b'}, {'access_token':'rotated'}),
                                     ({'access_token':'other'}, {'refresh_token':'old'})):
                result = storageService.updateMountConfig(mount,1,config,expectedTokens=expected)
                self.assertTrue(result['conflict'])
            stored = storageMapper.getMountById(mount)['config']
            self.assertEqual(('drive-a','rotated'),(stored['drive_id'],stored['access_token']))
            row = next(row for row in storageService.getMountList(self.engine) if row['id']==mount)
            self.assertEqual('',row['config']['refresh_token'])
        finally:
            engineService.releaseJobView(lease)

    def test_transaction_failure_rolls_back_mount_and_snapshot_deletes(self):
        client = engineService.getClientById(self.engine)
        with sqlite3.connect(self.db) as conn:
            conn.execute("create trigger refuse before delete on job_source_snapshot_meta "
                         "begin select raise(abort,'fixture rollback'); end")
        with self.assertRaisesRegex(sqlite3.DatabaseError,'fixture rollback'):
            storageService.removeMount(self.mount)
        self.assertSnapshots([1,2])
        self.assertEqual(self.mount, storageMapper.getMountById(self.mount)['id'])
        self.assertIs(client,engineService.getClientById(self.engine))

    def test_job_move_holds_view_through_final_snapshot(self):
        self.add('two')
        (self.root/'one'/'sample').write_bytes(b'local transfer')
        with sqlite3.connect(self.db) as conn:
            conn.execute("update job set srcPath='/one/', dstPath='/two/', method=2, isCron=2 where id=1")
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        finishing, resume, finished = threading.Event(), threading.Event(), threading.Event()
        commit = jobClient.JobTask.commitSourceSnapshot
        end = owner.finishRun
        def hold(task):
            finishing.set()
            self.assertTrue(resume.wait(5))
            commit(task)
        def done(task):
            end(task)
            finished.set()
        with mock.patch.object(jobClient.JobTask,'commitSourceSnapshot',hold), \
             mock.patch.object(owner,'finishRun',done), \
             mock.patch.object(jobClient.taskService.refreshService,'refresh_after_task'):
            self.assertTrue(owner.doJob())
            try:
                self.assertTrue(finishing.wait(10))
                with self.assertRaisesRegex(ValueError,'running job'):
                    storageService.removeMount(self.mount)
            finally:
                resume.set()
            self.assertTrue(finished.wait(5))
        self.assertFalse((self.root/'one'/'sample').exists())
        self.assertEqual(b'local transfer',(self.root/'two'/'sample').read_bytes())
        self.assertEqual({},engineService.activeRuns)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(2,conn.execute('select status from job_task').fetchone()[0])

    def test_start_failure_releases_job_lease(self):
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('cannot start')):
            with self.assertRaisesRegex(RuntimeError,'cannot start'):
                jobClient.JobTask(6, SimpleNamespace(job={'openlistId':self.engine}))
        self.assertEqual({}, engineService.activeRuns)

    def test_tracked_target_dir_never_uses_recursive_fallback(self):
        task = object.__new__(jobClient.JobTask)
        task.job = jobMapper.getJobById(1)
        task.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(task.job, None)
        task.taskId = 1
        task.breakFlag = task.scanFailed = False
        task.finish = []
        for answer in ('missing',False,1,RuntimeError('unsupported')):
            client = mock.Mock(spec=['deleteFile'] if answer == 'missing' else ['deleteFile','rmdirIfEmpty'])
            if isinstance(answer,Exception):
                client.rmdirIfEmpty.side_effect = answer
            elif answer != 'missing':
                client.rmdirIfEmpty.return_value = answer
            task.openlistClient = client
            with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
                self.assertFalse(task.delFile('/dst/', 'dir/', None))
            client.deleteFile.assert_not_called()

    def test_crypt_on_local_roundtrip_and_reference_protection(self):
        if 'crypt' not in storageService.getSupportedDrivers():
            self.skipTest('cryptography extras unavailable')
        mount = storageService.addMount({'engineId':self.engine,'driverType':'crypt','name':'vault',
            'config':{'target_mount_id':self.mount,'target_path':'/','encryption_key':'fixture-passphrase',
                      'encrypt_dir_names':True}})
        public = next(row for row in storageService.getMountList(self.engine) if row['id']==mount)
        self.assertEqual('',public['config']['encryption_key'])
        self.assertTrue(public['secretState']['encryption_key'])
        driver = engineService.getClientById(self.engine).mounts['vault']['driver']
        driver.upload('/note',io.BytesIO(b'example contents'),size=16)
        output = io.BytesIO()
        driver.download('/note',output)
        self.assertEqual(b'example contents',output.getvalue())
        backing = list((self.root/'one').iterdir())
        self.assertTrue(backing)
        self.assertNotIn('note',[p.name for p in backing])
        self.assertNotIn(b'example contents',backing[0].read_bytes())
        with self.assertRaisesRegex(ValueError,'referenc'):
            storageService.removeMount(self.mount)
