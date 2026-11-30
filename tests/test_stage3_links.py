import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from common import config, LNG, sqlInit
from mapper import jobLinkMapper
from service.syncJob import jobLinks, taskService


class JobLinksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / 'links.db')
        self.config_patch = mock.patch.object(config, 'sysConfig', new={
            'db': {'dbname': self.db},
            'server': {'password': 'test-only', 'passwdStr': 'test-only'},
        })
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.lang_patch = mock.patch.object(LNG, 'sysLanguage', new='en')
        self.lang_patch.start()
        self.addCleanup(self.lang_patch.stop)
        sqlInit.init_sql()
        with sqlite3.connect(self.db) as conn:
            conn.executemany('insert into job(id,enable,remark,srcPath,dstPath,method,isCron) '
                             'values(?,1,?,"/src","/dst",0,2)', [(1, 'source'), (2, 'target')])
            conn.execute('insert into job_task(jobId,status) values(1,1)')
        jobLinkMapper.ensureSchema()

    def test_rule_validation_and_finish_enqueues_once(self):
        link = jobLinks.create({'source': 1, 'targets': [2], 'condition': 'success', 'minutes': 3})
        with self.assertRaises(Exception):
            jobLinks.create({'source': 2, 'targets': [1], 'condition': 'finished', 'minutes': 0})
        task_id = sqlite3.connect(self.db).execute('select id from job_task').fetchone()[0]
        self.assertTrue(jobLinkMapper.finishAndEnqueue(task_id, 2, None, 100))
        self.assertFalse(jobLinkMapper.finishAndEnqueue(task_id, 2, None, 101))
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute('select linkId,target,due from job_dispatch').fetchall()
        self.assertEqual([(link, 2, 280)], rows)

    def test_interrupted_claim_is_not_replayed(self):
        jobLinkMapper.create(1, {2}, 'finished', 0)
        jobLinkMapper.finishAndEnqueue(1, 2, None, 100)
        dispatch_id = jobLinkMapper.due(100)[0]['id']
        self.assertTrue(jobLinkMapper.claim(dispatch_id, 100))
        self.assertFalse(jobLinkMapper.claim(dispatch_id, 101))
        jobLinkMapper.recoverInterrupted()
        with sqlite3.connect(self.db) as conn:
            result, detail = conn.execute('select result,detail from job_dispatch where id=?',
                                           (dispatch_id,)).fetchone()
        self.assertEqual(('failed', 'link_interrupted'), (result, detail))

    def test_success_condition_does_not_enqueue_partial_failure(self):
        jobLinkMapper.create(1, {2}, 'success', 0)
        self.assertTrue(jobLinkMapper.finishAndEnqueue(1, 3, None, 100))
        self.assertEqual([], jobLinkMapper.due(100))


    def test_dispatch_persistence_failure_marks_task_failed_without_partial_enqueue(self):
        jobLinkMapper.create(1, {2}, 'finished', 0)
        with sqlite3.connect(self.db) as conn:
            conn.execute("create trigger reject_dispatch before insert on job_dispatch "
                         "begin select raise(abort, 'fixture dispatch failure'); end")
        with self.assertLogs(level='ERROR'):
            taskService.updateJobTaskStatus(1, 2)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(6, conn.execute('select status from job_task where id=1').fetchone()[0])
            self.assertEqual(0, conn.execute('select count(*) from job_dispatch').fetchone()[0])

    def test_dispatch_skips_locked_target_without_nested_lock(self):
        jobLinkMapper.create(1, {2}, 'finished', 0)
        jobLinkMapper.finishAndEnqueue(1, 2, None, 100)
        locked = mock.Mock()
        locked.job = {'enable': 1}
        locked.runLock.acquire.return_value = False
        with mock.patch('service.syncJob.jobService.getJobClientById', return_value=locked):
            jobLinks.dispatchDue(100)
        locked.doJob.assert_not_called()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(('skipped', 'link_updating'),
                             conn.execute('select result,detail from job_dispatch').fetchone())

    def test_dispatch_launches_with_already_acquired_lock(self):
        jobLinkMapper.create(1, {2}, 'finished', 0)
        jobLinkMapper.finishAndEnqueue(1, 2, None, 100)
        client = mock.Mock()
        client.job = {'enable': 1}
        client.runLock.acquire.return_value = True
        client.doJob.return_value = True
        with mock.patch('service.syncJob.jobService.getJobClientById', return_value=client):
            jobLinks.dispatchDue(100)
        client.doJob.assert_called_once_with(lockAcquired=True)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual('executed', conn.execute('select result from job_dispatch').fetchone()[0])

    def test_started_job_keeps_run_lock_if_dispatch_history_write_fails(self):
        import threading
        jobLinkMapper.create(1, {2}, 'finished', 0)
        jobLinkMapper.finishAndEnqueue(1, 2, None, 100)
        client = mock.Mock(job={'enable': 1}, runLock=threading.Lock())
        client.doJob.return_value = True
        with mock.patch('service.syncJob.jobService.getJobClientById', return_value=client), \
                mock.patch.object(jobLinkMapper, 'setResult', side_effect=sqlite3.OperationalError('fixture failure')), \
                self.assertLogs(level='ERROR'):
            jobLinks.dispatchDue(100)
        self.assertTrue(client.runLock.locked())
        client.finishRun.assert_not_called()
        jobLinks.dispatchDue(100)
        client.doJob.assert_called_once_with(lockAcquired=True)
