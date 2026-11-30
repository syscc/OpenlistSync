"""Exercise production retry admission, scanner, transfer threads and SQLite finalization."""
import threading
from unittest import mock

from mapper import jobMapper
from service.syncJob import jobClient, jobService, taskService
from test_backend_stage2 import TemporaryDatabaseTest


class RetryAcceptanceTests(TemporaryDatabaseTest):
    def setUp(self):
        super().setUp()
        with self.connect() as db:
            db.execute("insert into job(id,openlistId,srcPath,dstPath,method,isCron) values(1,7,'/src/','/dst/',0,2)")
            db.execute('insert into job_task(id,jobId,status) values(21,1,3)')
            db.executemany("insert into job_task_item(id,taskId,srcPath,dstPath,fileName,fileSize,type,status,isPath,errMsg) "
                           "values(?,21,'/src/','/dst/',?,3,0,7,0,'original failure')", [(1,'first'),(2,'second'),(3,'third')])
        self.owner = jobClient.JobClient(jobMapper.getJobById(1))
        self.client = mock.Mock()
        self.metadata = {'is_dir':False,'size':3,'sha256':'a'*64}
        self.client.fileInfo.return_value = self.metadata
        self.child_started, self.release = threading.Event(), threading.Event()
        for patch in (mock.patch.dict(jobService.jobClientList, {1:self.owner}),
                      mock.patch.object(jobClient.openlistService, 'getClientById', return_value=self.client),
                      mock.patch.object(taskService.notifyService, 'getNotifyList', return_value=[]),
                      mock.patch.object(taskService.refreshService, 'refresh_after_task')):
            patch.start(); self.addCleanup(patch.stop)
        self.addCleanup(self.release.set)

    def wait(self):
        self.assertTrue(self.owner.runLock.acquire(timeout=8), 'retry failed to settle')
        self.owner.runLock.release()

    def hold(self):
        self.child_started.set()
        if not self.release.wait(5):
            raise TimeoutError('fixture deadline')

    def test_append_after_preparation_while_actual_copy_is_running(self):
        def copy(src, dst, name):
            if name == 'first': self.hold()
        self.client.copyFile.side_effect = copy
        stale = jobMapper.getFailedJobTaskItems(21, 1)
        first = jobService.retryFiles(21, 1)
        try:
            self.assertTrue(self.child_started.wait(4))
            self.assertEqual({'id':first['id'],'count':0}, jobService.retryFiles(21, 1))
            self.assertEqual({'id':first['id'],'count':1}, jobService.retryFiles(21, 2))
        finally:
            self.release.set(); self.wait()
        self.assertEqual({'id':None,'count':0}, self.owner.retryFiles(stale))
        with self.connect() as db:
            self.assertEqual([(7,'original failure',2,100),(7,'original failure',2,100)], db.execute(
                'select status,errMsg,retryStatus,retryProgress from job_task_item where id in (1,2) order by id').fetchall())
            self.assertEqual([(1,2),(2,2)], db.execute('select originalItemId,status from job_task_item where taskId=? order by originalItemId', (first['id'],)).fetchall())
            self.assertEqual(2, db.execute('select count(*) from job_task').fetchone()[0])

    def test_cancel_during_setup_rejects_late_input_and_finishes_every_accepted_row(self):
        def setup_error():
            self.hold(); raise RuntimeError('fixture initialization failed')
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', side_effect=setup_error):
            first = jobService.retryFiles(21, 1)
            try:
                self.assertTrue(self.child_started.wait(3))
                self.assertEqual(1, jobService.retryFiles(21, 2)['count'])
                self.owner.abortJob()
                with self.assertRaises(Exception): jobService.retryFiles(21, 3)
            finally:
                self.release.set(); self.wait()
        with self.connect() as db:
            self.assertEqual([(1,7),(2,7)], db.execute('select originalItemId,status from job_task_item where taskId=? order by originalItemId',(first['id'],)).fetchall())
            self.assertEqual([(7,), (7,), (None,)],db.execute('select retryStatus from job_task_item where taskId=21 order by id').fetchall())
        self.client.copyFile.assert_not_called()

    def test_multi_target_move_is_not_success_until_final_verification(self):
        with self.connect() as db:
            db.execute("update job set method=2,dstPath='/dst/:/other/' where id=1")
            db.execute("update job_task_item set type=2,fileName='same' where id in (1,2)")
            db.execute("update job_task_item set dstPath='/other/' where id=2")
        self.owner.job = jobMapper.getJobById(1)
        def info(path):
            if path == '/dst/same':
                self.hold(); return {**self.metadata, 'sha256':'b'*64}
            return self.metadata
        self.client.fileInfo.side_effect = info
        self.client.copyFile.return_value = None
        items = jobMapper.getFailedJobTaskItems(21)[:2]
        started = self.owner.retryFiles(items)
        try:
            self.assertTrue(self.child_started.wait(4))
            with self.connect() as db:
                self.assertEqual([(1,), (1,)], db.execute('select retryStatus from job_task_item where id in (1,2)').fetchall())
        finally:
            self.release.set(); self.wait()
        self.client.deleteFile.assert_not_called()
        self.assertEqual(2,self.client.copyFile.call_count)
        with self.connect() as db:
            self.assertEqual([(7,), (7,)], db.execute('select retryStatus from job_task_item where id in (1,2)').fetchall())
            self.assertEqual([(1,7),(2,7)],db.execute('select originalItemId,status from job_task_item where taskId=? order by originalItemId',(started['id'],)).fetchall())

    def test_interrupted_claim_can_be_retried_and_old_progress_cannot_win(self):
        items = jobMapper.getFailedJobTaskItems(21,1)
        old, _ = jobMapper.claimRetryItems(1,items)
        jobMapper.updateJobTaskStatusByStatus()
        current, rows = jobMapper.claimRetryItems(1,items)
        self.assertNotEqual(old,current)
        self.assertEqual([1],[r['id'] for r in rows])
        jobMapper.retryProgress(1,old,90)
        with self.connect() as db:
            self.assertEqual((current,0,0),db.execute('select retryTaskId,retryStatus,retryProgress from job_task_item where id=1').fetchone())
