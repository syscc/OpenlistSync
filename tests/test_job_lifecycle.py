import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import config, LNG, sqlInit
from mapper import jobMapper
from service.syncJob import jobClient, taskService


class JobLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / 'jobs.db')
        self.patch(config, 'sysConfig', new={
            'db': {'dbname': self.db},
            'server': {'password': 'test-only', 'passwdStr': 'test-only'},
        })
        self.patch(LNG, 'sysLanguage', new='en')
        sqlInit.init_sql()
        with sqlite3.connect(self.db) as conn:
            conn.execute("insert into job(id, enable, openlistId, srcPath, dstPath, method, isCron) "
                         "values(1, 1, 6, '/src', '/dst', 0, 2)")
        self.client = jobClient.JobClient(jobMapper.getJobById(1))
        self.remote = mock.Mock()
        info = {'is_dir': False, 'size': 17}
        self.remote.fileListDetailApi.side_effect = lambda path, *_: {'sample': info} if path == '/src/' else {}
        self.remote.fileInfo.return_value = info
        self.remote.copyFile.return_value = None
        self.patch(jobClient.openlistService, 'getClientById', return_value=self.remote)
        self.notifications = self.patch(taskService.notifyService, 'getNotifyList', return_value=[])
        self.refresh = self.patch(taskService.refreshService, 'refresh_after_task')
        self.finished = threading.Event()
        release = self.client.finishRun

        def signal(task=None):
            release(task)
            self.finished.set()

        self.patch(self.client, 'finishRun', side_effect=signal)

    def patch(self, obj, attr, **options):
        patcher = mock.patch.object(obj, attr, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def assert_completed(self, status):
        self.assertTrue(self.finished.wait(8), 'job did not finish')
        self.assertFalse(self.client.runLock.locked())
        self.assertIsNone(self.client.currentJobTask)
        with sqlite3.connect(self.db) as conn:
            actual, summary = conn.execute('select status, taskNum from job_task order by id desc limit 1').fetchone()
            items = conn.execute('select fileName, status from job_task_item where taskId=(select max(id) from job_task) order by id').fetchall()
        self.assertEqual(status, actual)
        self.assertEqual(len(items), json.loads(summary)['allNum'])
        return items

    def test_job_timeout_changes_take_effect_on_next_supervisor_check(self):
        task = object.__new__(jobClient.JobTask)
        task.breakFlag = False
        task.startedAt = jobClient.time.monotonic() - 2
        task.timedOut = False
        self.patch(jobClient, 'getConfig', return_value={'server': {'timeout': 72}})
        task.checkTimeout()
        self.assertFalse(task.timedOut)
        jobClient.getConfig.return_value = {'server': {'timeout': 0}}
        task.checkTimeout()
        self.assertFalse(task.timedOut)
        jobClient.getConfig.return_value = {'server': {'timeout': 0.0001}}
        task.checkTimeout()
        self.assertTrue(task.timedOut)
        self.assertTrue(task.breakFlag)

    def test_normal_worker_commits_results_and_releases_job(self):
        self.assertTrue(self.client.doJob())
        self.assertEqual([('sample', 2)], self.assert_completed(2))
        self.remote.copyFile.assert_called_once_with('/src/', '/dst/', 'sample')
        self.assertEqual(1, jobMapper.getSourceSnapshot(1)['meta']['initialized'])

    def test_full_transfer_queue_drains_every_item_before_publishing_history(self):
        files = {f'file-{i}': {'is_dir': False, 'size': i} for i in range(8)}
        self.remote.fileListDetailApi.side_effect = lambda path, *_: files if path == '/src/' else {}
        with mock.patch.object(jobClient, '_MAX_WAITING_COPY', 2):
            self.assertTrue(self.client.doJob())
            self.assertCountEqual([(name, 2) for name in files], self.assert_completed(2))
        self.assertEqual(len(files), self.remote.copyFile.call_count)

    def test_retry_worker_is_silent_and_keeps_snapshot_untouched(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute('insert into job_task(id,jobId,status) values(70,1,3)')
            conn.execute("insert into job_task_item(id,taskId,srcPath,dstPath,fileName,fileSize,type,status,isPath) "
                         "values(7,70,'/src/','/dst/','sample',17,0,7,0)")
        result = self.client.retryFiles(jobMapper.getFailedJobTaskItems(70))
        self.assertEqual(1, result['count'])
        self.assertEqual([('sample', 2)], self.assert_completed(2))
        self.notifications.assert_not_called()
        self.refresh.assert_not_called()
        self.assertEqual(0, jobMapper.getSourceSnapshot(1)['meta']['initialized'])

    def test_scan_setup_error_records_failure_and_releases_job(self):
        self.patch(jobClient.configService, 'getGlobalExclude', side_effect=RuntimeError('config unavailable'))
        with self.assertLogs(level='ERROR'):
            self.assertTrue(self.client.doJob())
            self.assertEqual([(None, 7)], self.assert_completed(6))
        self.remote.copyFile.assert_not_called()
        self.remote.deleteFile.assert_not_called()
        self.assertEqual(0, jobMapper.getSourceSnapshot(1)['meta']['initialized'])
