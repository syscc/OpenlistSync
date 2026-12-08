"""Stage 2 regression tests: task file statistics, latest task aggregation, and
lastTask/taskNum enrichment for the job and task list APIs.

Task-item aggregation is exercised against a real (temporary) SQLite schema; the
service layer is exercised with mocks so no OpenList instance, scheduler thread,
or real data/ runtime state is touched.
"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from common import config, sqlInit
from common.LNG import set_context_lang
from mapper import jobMapper
from service.syncJob import jobClient, jobService, taskService


PASSWORD_KEY = 'password'


class ImmediateThread:
    """Runs the target synchronously so assertions do not race the worker."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


class TemporaryEnvironment(unittest.TestCase):
    """Runs in a temporary cwd with config.sysConfig bound to a temporary database.

    Nothing in the test process is allowed to touch the real data/ runtime state:
    the cwd is replaced and the database path always lives under the temp dir.
    """

    def setUp(self):
        set_context_lang('en')
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_cwd = os.getcwd()
        self.previous_config = config.sysConfig
        os.chdir(self.temp_dir.name)
        Path('data').mkdir()
        self.db_path = str(Path(self.temp_dir.name) / 'stage2.db')
        config.sysConfig = {
            'db': {'dbname': self.db_path},
            'server': {'passwdStr': config.DEFAULT_PASSWORD, PASSWORD_KEY: config.DEFAULT_PASSWORD},
        }

    def tearDown(self):
        config.sysConfig = self.previous_config
        os.chdir(self.previous_cwd)
        self.temp_dir.cleanup()


class TemporaryDatabaseTest(TemporaryEnvironment):
    """Temporary environment with a freshly initialised real SQLite schema."""

    def setUp(self):
        super().setUp()
        sqlInit.init_sql()

    def connect(self):
        return sqlite3.connect(self.db_path)

    def add_task(self, task_id, job_id, status=1, create_time=1000, run_time=None,
                 task_num=None, err_msg=None):
        with self.connect() as conn:
            conn.execute('insert into job_task (id, jobId, status, errMsg, runTime, taskNum, createTime) '
                         'values (?, ?, ?, ?, ?, ?, ?)',
                         (task_id, job_id, status, err_msg, run_time, task_num, create_time))

    def add_item(self, task_id, operation, status, file_size, is_path=0, rapid_upload=0, dst='/dst/'):
        with self.connect() as conn:
            conn.execute('insert into job_task_item (taskId, srcPath, dstPath, isPath, fileName, '
                         'fileSize, type, openlistTaskId, status, progress, errMsg, rapidUpload) '
                         "values (?, '/src/', ?, ?, 'f.mkv', ?, ?, null, ?, null, null, ?)",
                         (task_id, dst, is_path, file_size, operation, status, rapid_upload))

    def add_job(self, job_id):
        with self.connect() as conn:
            conn.execute("insert into job (id, enable, remark, srcPath, dstPath, method, interval, isCron) "
                         "values (?, 0, null, '/src/', '/dst/', 0, 60, 0)", (job_id,))


class TaskFileStatsTests(TemporaryDatabaseTest):
    """Task-item persistence, filters, and stats against real SQLite."""

    def test_old_table_upgrade_is_repeatable_and_defaults_existing_rows(self):
        with self.connect() as conn:
            conn.execute('insert into job_task_item(id, taskId) values (1, 99)')
            conn.execute('alter table job_task_item drop column rapidUpload')
            sqlInit._reconcile_current_schema(conn.cursor())
            sqlInit._reconcile_current_schema(conn.cursor())
            columns = {row[1] for row in conn.execute('pragma table_info(job_task_item)')}
            self.assertIn('rapidUpload', columns)
            self.assertEqual((0,), conn.execute('select rapidUpload from job_task_item where id=1').fetchone())
            self.assertEqual(('0',), conn.execute("select dflt_value from pragma_table_info('job_task_item') "
                                                "where name='rapidUpload'").fetchone())

    def test_copy_callback_item_is_persisted_with_rapid_flag(self):
        task = object.__new__(jobClient.JobTask)
        task.taskId = 505
        task.finish = []
        task.copyHook('/src/', '/dst/', 'file', 23, status=2, rapidUpload=True)
        task.copyHook('/src/', '/dst/', 'failed', 24, status=7, rapidUpload=True)
        task.copyHook('/src/', '/dst/', 'directory', None, status=2, isPath=1, rapidUpload=True)
        jobMapper.addJobTaskItemMany(task.finish)
        with self.connect() as conn:
            rows = conn.execute('select fileName, status, rapidUpload from job_task_item '
                                'where taskId=505 order by id').fetchall()
        self.assertEqual([('file', 2, 1), ('failed', 7, 0), ('directory', 2, 0)], rows)

    def test_task_service_assembles_rapid_upload_stats_from_persisted_success_files(self):
        self.add_job(506)
        self.add_task(506, 506, status=2, task_num='{}')
        task = object.__new__(jobClient.JobTask)
        task.taskId = 506
        task.finish = []
        task.copyHook('/src/', '/dst1/', 'a', 11, status=2, rapidUpload=True)
        task.copyHook('/src/', '/dst2/', 'a', 11, status=2, rapidUpload=True)
        task.copyHook('/src/', '/dst/', 'bad', 7, status=7, rapidUpload=True)
        task.delHook('/dst/', 'delete', 100, status=2)
        jobMapper.addJobTaskItemMany(task.finish)
        result = taskService.getTaskList({'id': 506})
        stats = result['taskList'][0]['fileStats']
        self.assertEqual({'count': 2, 'size': 22}, stats['rapidUpload'])
        self.assertEqual({'count': 2, 'size': 22}, stats['copy'])
        self.assertEqual({'count': 1, 'size': 7}, stats['failed'])
        self.assertEqual({'count': 1, 'size': 100}, stats['delete'])

    def stats(self, task_ids):
        rows = jobMapper.getTaskFileStats(task_ids)
        return {(row['taskId'], row['operation']): (row['num'], row['bytes']) for row in rows}

    def test_empty_and_unknown_task_lists_return_no_rows(self):
        self.assertEqual([], jobMapper.getTaskFileStats([]))
        self.assertEqual([], jobMapper.getTaskFileStats(None))
        self.assertEqual([], jobMapper.getTaskFileStats([424242]))
        self.assertEqual({}, self.stats([424242]))

    def test_counts_and_sizes_are_grouped_per_task_and_operation(self):
        self.add_task(501, 1)
        self.add_task(502, 1)
        self.add_task(503, 1)
        # task 501: copy success x2, copy failure, move success, delete success,
        # delete failure, plus rows that must be excluded.
        self.add_item(501, 0, 2, 10)
        self.add_item(501, 0, 2, 20)
        self.add_item(501, 0, 7, 7)
        self.add_item(501, 2, 2, 100)
        self.add_item(501, 1, 2, 3)
        self.add_item(501, 1, 7, 11)
        self.add_item(501, 0, 2, 999, is_path=1)   # directory: excluded
        self.add_item(501, 0, 0, 1)                 # waiting: excluded
        self.add_item(501, 0, 1, 2)                 # running: excluded
        self.add_item(501, 3, 2, 4)                 # unknown operation: excluded
        # task 502: one copy success. task 503: no items.
        self.add_item(502, 0, 2, 5)

        self.assertEqual({
            (501, 'copy'): (2, 30),
            (501, 'failed'): (2, 18),
            (501, 'move'): (1, 100),
            (501, 'delete'): (1, 3),
            (502, 'copy'): (1, 5),
        }, self.stats([501, 502, 503]))

    def test_rapid_upload_is_successful_copy_move_subtotal_without_double_counting(self):
        self.add_task(510, 1)
        self.add_item(510, 0, 2, 10, rapid_upload=1, dst='/a/')
        self.add_item(510, 0, 2, 20, rapid_upload=1, dst='/b/')
        self.add_item(510, 2, 2, 30, rapid_upload=1)
        self.add_item(510, 0, 7, 40, rapid_upload=1)
        self.add_item(510, 0, 1, 50, rapid_upload=1)
        self.add_item(510, 1, 2, 60, rapid_upload=1)
        rows = jobMapper.getTaskFileStats([510])
        stats = {row['operation']: (row['num'], row['bytes']) for row in rows}
        self.assertEqual((2, 30), stats['copy'])
        self.assertEqual((1, 30), stats['move'])
        self.assertEqual((3, 60), stats['rapidUpload'])

    def test_rapid_upload_filter_combines_with_status_type_and_pagination_count(self):
        self.add_task(509, 1)
        self.add_item(509, 0, 2, 10, rapid_upload=1, dst='/a/')
        self.add_item(509, 0, 2, 20, rapid_upload=1, dst='/b/')
        self.add_item(509, 0, 7, 30, rapid_upload=1, dst='/c/')
        self.add_item(509, 2, 2, 40, rapid_upload=1, dst='/d/')
        result = jobMapper.getJobTaskItemList({
            'taskId': 509, 'rapidUpload': 1, 'status': 2, 'type': 0, 'pageNum': 2, 'pageSize': 1,
        })
        self.assertEqual(2, result['count'])
        self.assertEqual(1, len(result['list']))
        self.assertIn(result['list'][0]['dstPath'], ('/a/', '/b/'))

    def test_failed_move_verification_clears_rapid_flag_on_persisted_rows(self):
        task = object.__new__(jobClient.JobTask)
        task.taskId = 4
        task.job = {'method': 2, 'srcPath': '/src/', 'dstPath': '/dst/'}
        task.finish = []
        task.moveLock = __import__('threading').RLock()
        key = ('/src/', 'file')
        task.moveGroups = {key: {'items': [{'srcPath': '/src/', 'dstPath': '/dst/', 'fileName': 'file',
                                            'fileSize': 5, 'openlistTaskId': 'x', 'status': 2,
                                            'errMsg': None, 'rapidUpload': 1, 'createTime': 1}],
                                 'targets': {'/dst/': {'status': 7, 'errMsg': 'verification failed'}},
                                 'itemsRecorded': False, 'srcPath': '/src/', 'fileName': 'file',
                                 'size': 5}}
        task._failMoveGroup(task.moveGroups[key], 'verification failed')
        self.assertEqual([0], [item['rapidUpload'] for item in task.finish])

    def test_failures_are_collapsed_into_one_bucket_per_task(self):
        """Current contract: status=7 rows are reported as operation 'failed',
        losing the underlying copy/move/delete type."""
        self.add_task(511, 1)
        self.add_item(511, 0, 7, 4)
        self.add_item(511, 2, 7, 6)

        self.assertEqual({(511, 'failed'): (2, 10)}, self.stats([511]))

    def test_other_tasks_are_not_mixed_in(self):
        self.add_task(521, 1)
        self.add_task(522, 1)
        self.add_item(521, 0, 2, 8)
        self.add_item(522, 0, 2, 9)

        self.assertEqual({(521, 'copy'): (1, 8)}, self.stats([521]))


class LatestJobTaskTests(TemporaryDatabaseTest):
    """jobMapper.getLatestJobTaskList against the real schema."""

    def latest(self, job_ids):
        return {row['jobId']: row for row in jobMapper.getLatestJobTaskList(job_ids)}

    def test_empty_job_list_returns_no_rows(self):
        self.assertEqual([], jobMapper.getLatestJobTaskList([]))
        self.assertEqual([], jobMapper.getLatestJobTaskList(None))

    def test_newest_task_wins_and_item_counts_are_aggregated(self):
        self.add_job(1)
        task_num = json.dumps({'allNum': 10, 'successNum': 4, 'duration': 60, 'endTime': 2000})
        self.add_task(10, 1, status=2, create_time=100, run_time=110, task_num=json.dumps({'allNum': 2}))
        self.add_task(11, 1, status=3, create_time=200, run_time=210, task_num=task_num,
                      err_msg='partial failure')
        # older task items must not be aggregated
        self.add_item(10, 0, 2, 500)
        self.add_item(10, 0, 7, 500)
        # newest task items
        self.add_item(11, 0, 2, 10)               # copy success file
        self.add_item(11, 2, 2, 20)               # move success file
        self.add_item(11, 1, 2, 30)               # delete success: not a synced file
        self.add_item(11, 0, 2, 99, is_path=1)    # success directory
        self.add_item(11, 0, 7, 5)                # failed file
        self.add_item(11, 0, 7, 88, is_path=1)    # failed directory: size not counted
        self.add_item(11, 0, 5, 1)                # other (error/retry)
        self.add_item(11, 2, 4, 2)                # other (cancelled)
        self.add_item(11, 0, 0, 3)                # waiting
        self.add_item(11, 1, 1, 4)                # running

        row = self.latest([1])[1]

        self.assertEqual(11, row['id'])
        self.assertEqual(1, row['jobId'])
        self.assertEqual(3, row['status'])
        self.assertEqual('partial failure', row['errMsg'])
        self.assertEqual(210, row['runTime'])
        self.assertEqual(200, row['createTime'])
        self.assertEqual(task_num, row['taskNum'])
        self.assertEqual(10, row['itemAllNum'])
        self.assertEqual(4, row['itemSuccessNum'])
        self.assertEqual(2, row['itemFailNum'])
        self.assertEqual(2, row['itemOtherNum'])
        self.assertEqual(2, row['successFileNum'])
        self.assertEqual(30, row['successFileSize'])
        self.assertEqual(5, row['failFileSize'])

    def test_ties_break_on_the_larger_task_id(self):
        self.add_job(2)
        self.add_task(20, 2, status=2, create_time=300)
        self.add_task(21, 2, status=2, create_time=300)
        self.add_item(20, 0, 2, 500)
        self.add_item(21, 0, 2, 7)

        row = self.latest([2])[2]

        self.assertEqual(21, row['id'])
        self.assertEqual(1, row['successFileNum'])
        self.assertEqual(7, row['successFileSize'])

    def test_jobs_without_tasks_are_absent(self):
        self.add_job(3)

        self.assertEqual({}, self.latest([3]))

    def test_partial_selection_only_returns_requested_jobs(self):
        for job_id in (1, 2, 3):
            self.add_job(job_id)
            self.add_task(job_id * 10, job_id, status=2, create_time=100 + job_id)
        self.add_task(99, 9, status=2, create_time=999)

        rows = jobMapper.getLatestJobTaskList([1, 3])

        self.assertEqual({1, 3}, {row['jobId'] for row in rows})
        self.assertEqual({10, 30}, {row['id'] for row in rows})

    def test_latest_task_without_items_reports_zeros(self):
        self.add_job(4)
        self.add_task(40, 4, status=2, create_time=400, run_time=401, task_num=None)

        row = self.latest([4])[4]

        self.assertEqual(40, row['id'])
        for key in ('itemAllNum', 'itemSuccessNum', 'itemFailNum', 'itemOtherNum',
                    'successFileNum', 'successFileSize', 'failFileSize'):
            self.assertEqual(0, row[key], key)


class UpdateJobTaskStatusTests(TemporaryEnvironment):
    """taskService.updateJobTaskStatus records endTime/duration in taskNum."""

    def setUp(self):
        super().setUp()
        self.job = {'id': 5, 'remark': None, 'srcPath': '/src/', 'dstPath': '/dst1/:/dst2/'}

    def task_list(self, success_sizes=(10, 20), fail_count=1, other_count=2):
        task_list = {index: [] for index in range(10)}
        task_list[2] = [{'fileSize': size, 'type': 0} for size in success_sizes]
        task_list[7] = [{'fileSize': 5, 'type': 0} for _ in range(fail_count)]
        task_list[-1] = [{'fileSize': 1, 'type': 0} for _ in range(other_count)]
        return task_list

    def call(self, status, create_time, task_list=None, err_msg=None, notify_list=None):
        patches = [
            (mock.patch.object(taskService.jobLinkMapper, 'finishAndEnqueue', return_value=True) if status in (2, 3)
             else mock.patch.object(taskService.jobMapper, 'updateJobTaskStatus')),
            mock.patch.object(taskService.jobMapper, 'getJobByTaskId', return_value=self.job),
            mock.patch.object(taskService.jobMapper, 'updateJobTaskNumMany'),
            mock.patch.object(taskService.notifyService, 'getNotifyList', return_value=notify_list or []),
            mock.patch.object(taskService, 'threading', SimpleNamespace(Thread=ImmediateThread)),
            mock.patch.object(taskService.refreshService, 'refresh_after_task'),
        ]
        started = [patch.start() for patch in patches]
        try:
            taskService.updateJobTaskStatus(77, status, errMsg=err_msg, taskList=task_list,
                                            createTime=create_time)
        finally:
            for patch in reversed(patches):
                patch.stop()
        update_status, _, update_num, _, _, refresh = started
        payload = update_num.call_args.args[0]
        return update_status, update_num, refresh, payload

    def test_success_status_records_end_time_and_duration(self):
        create_time = int(time.time()) - 125
        update_status, update_num, refresh, payload = self.call(2, create_time, self.task_list())

        update_status.assert_called_once_with(77, 2, None, mock.ANY)
        self.assertEqual(1, len(payload))
        self.assertEqual(77, payload[0]['taskId'])
        task_num = json.loads(payload[0]['taskNum'])
        self.assertIn('endTime', task_num)
        self.assertEqual(task_num['endTime'] - create_time, task_num['duration'])
        self.assertGreaterEqual(task_num['endTime'], create_time + 124)
        self.assertEqual({'waitNum': 0, 'runningNum': 0, 'successNum': 2, 'failNum': 1,
                          'otherNum': 2, 'allNum': 5, 'duration': 125, 'sumSize': 30},
                         {key: task_num[key] for key in
                          ('waitNum', 'runningNum', 'successNum', 'failNum', 'otherNum',
                           'allNum', 'duration', 'sumSize')})
        refresh.assert_called_once_with(self.job, 2)

    def test_partially_failed_and_failed_statuses_also_record_end_time(self):
        for status, expect_refresh in ((3, 1), (6, 0)):
            with self.subTest(status=status):
                create_time = int(time.time()) - 7
                update_status, _, refresh, payload = self.call(
                    status, create_time, self.task_list(success_sizes=(1,)), err_msg='boom')

                update_status.assert_called_once_with(77, status, 'boom', *([mock.ANY] if status in (2, 3) else []))
                task_num = json.loads(payload[0]['taskNum'])
                self.assertEqual(task_num['endTime'] - create_time, task_num['duration'])
                self.assertGreaterEqual(task_num['endTime'], create_time + 6)
                self.assertEqual(expect_refresh, refresh.call_count)

    def test_missing_create_time_with_task_list_does_not_raise(self):
        """A missing createTime must not be passed into duration formatting."""
        _, _, _, payload = self.call(2, None, self.task_list())

        task_num = json.loads(payload[0]['taskNum'])
        self.assertIn('endTime', task_num)
        self.assertIsNone(task_num['duration'])

    def test_task_num_is_rebuilt_from_database_when_no_task_list_is_passed(self):
        count_patches = [mock.patch.object(taskService.jobMapper, 'getJobTaskCountByStatus',
                                           side_effect=lambda task_id, status: status),
                         mock.patch.object(taskService.jobMapper, 'getJobTaskCountByOther', return_value=6),
                         mock.patch.object(taskService.jobMapper, 'getJobTaskCountByAll', return_value=42)]
        for patch in count_patches:
            patch.start()
        try:
            _, _, _, payload = self.call(6, int(time.time()))
        finally:
            for patch in count_patches:
                patch.stop()

        task_num = json.loads(payload[0]['taskNum'])
        self.assertEqual(42, task_num['allNum'])
        self.assertEqual(6, task_num['otherNum'])
        self.assertIn('endTime', task_num)
        # The legacy rebuild path has no createTime, so no duration is recorded.
        self.assertNotIn('duration', task_num)

    def test_notification_failure_does_not_block_task_num_update(self):
        notify = {'id': 3, 'method': 4, 'params': json.dumps({'url': 'https://hook.test/x'})}
        with mock.patch.object(taskService.notifyService, 'sendNotify',
                               side_effect=Exception('notify failed')), \
                self.assertLogs(level='ERROR'):
            _, update_num, _, payload = self.call(2, int(time.time()) - 3, self.task_list(),
                                                  notify_list=[notify])

        self.assertEqual(77, update_num.call_args.args[0][0]['taskId'])
        self.assertIn('endTime', json.loads(payload[0]['taskNum']))


def task_row(task_id=1, job_id=9, status=2, run_time=1000, create_time=990, task_num=None):
    return {'id': task_id, 'jobId': job_id, 'status': status, 'errMsg': None,
            'runTime': run_time, 'createTime': create_time, 'taskNum': task_num}


class GetTaskListTests(TemporaryEnvironment):
    """taskService.getTaskList enriches rows with fileStats and endTime/duration."""

    def call(self, job_task_list, stats=None, count_side_effect=None):
        stats = stats or []
        patches = [
            mock.patch.object(taskService.jobMapper, 'getJobTaskList', return_value=job_task_list),
            mock.patch.object(taskService.jobMapper, 'getTaskFileStats', return_value=stats),
            mock.patch.object(taskService.jobMapper, 'updateJobTaskNumMany'),
            mock.patch.object(taskService, 'threading', SimpleNamespace(Thread=ImmediateThread)),
            mock.patch.object(taskService, 'getCuTaskNum',
                              side_effect=count_side_effect or (lambda task_id: {
                                  'waitNum': 0, 'runningNum': 0, 'successNum': 1, 'failNum': 0,
                                  'otherNum': 0, 'allNum': 1})),
        ]
        started = [patch.start() for patch in patches]
        try:
            result = taskService.getTaskList({'id': 9})
        finally:
            for patch in reversed(patches):
                patch.stop()
        return result, started[0], started[1], started[2]

    def test_duration_only_task_num_gains_end_time(self):
        rows = [task_row(1, task_num=json.dumps({'allNum': 3, 'successNum': 2, 'duration': 90}))]

        result, _, _, _ = self.call({'list': rows, 'count': 1})

        task = result['taskList'][0]
        self.assertEqual(1090, task['endTime'])
        self.assertEqual(90, task['duration'])
        self.assertEqual(3, task['allNum'])
        self.assertEqual(2, task['successNum'])
        self.assertEqual(1, result['count'])

    def test_end_time_only_task_num_gains_duration(self):
        rows = [task_row(2, task_num=json.dumps({'allNum': 1, 'endTime': 1200}))]

        result, _, _, _ = self.call([rows[0]])

        task = result['taskList'][0]
        self.assertEqual(1200, task['endTime'])
        self.assertEqual(200, task['duration'])

    def test_end_time_before_start_is_clamped_to_zero(self):
        rows = [task_row(2, run_time=1000, task_num=json.dumps({'endTime': 900}))]

        result, _, _, _ = self.call([rows[0]])

        self.assertEqual(0, result['taskList'][0]['duration'])

    def test_file_stats_are_attached_per_task(self):
        rows = [task_row(1, task_num=json.dumps({'allNum': 1})),
                task_row(2, create_time=500, run_time=500,
                         task_num=json.dumps({'allNum': 1}))]
        stats = [{'taskId': 1, 'operation': 'copy', 'num': 2, 'bytes': 30},
                 {'taskId': 1, 'operation': 'failed', 'num': 1, 'bytes': 7}]

        result, _, stats_mock, _ = self.call(rows, stats=stats)

        stats_mock.assert_called_once_with([1, 2])
        self.assertEqual({'copy': {'count': 2, 'size': 30},
                          'failed': {'count': 1, 'size': 7}},
                         result['taskList'][0]['fileStats'])
        self.assertEqual({}, result['taskList'][1]['fileStats'])

    def test_completed_task_without_end_fields_keeps_them_unset(self):
        rows = [task_row(3)]

        result, _, _, _ = self.call([rows[0]])

        self.assertNotIn('endTime', result['taskList'][0])
        self.assertNotIn('duration', result['taskList'][0])

    def test_unfinished_task_is_not_enriched(self):
        rows = [task_row(4, status=1, task_num=json.dumps({'allNum': 0, 'duration': 5}))]

        result, _, _, _ = self.call([rows[0]])

        task = result['taskList'][0]
        self.assertEqual(5, task['duration'])
        self.assertNotIn('endTime', task)

    def test_task_list_and_data_list_aliases_are_returned(self):
        rows = [task_row(1, task_num=json.dumps({'allNum': 0})), task_row(2, task_num=json.dumps({'allNum': 0})),
                task_row(3, task_num=json.dumps({'allNum': 0}))]

        for payload in ({'list': list(rows), 'count': 3}, list(rows)):
            with self.subTest(payload_type=type(payload).__name__):
                result, _, _, _ = self.call(payload)
                self.assertIs(result['taskList'], result['dataList'])
                self.assertEqual([1, 2, 3], [item['id'] for item in result['taskList']])
                self.assertNotIn('list', result)

    def test_legacy_rows_without_task_num_are_recomputed_and_persisted(self):
        rows = [task_row(1, task_num=None), task_row(2, status=1, task_num=None)]
        computed = {'waitNum': 0, 'runningNum': 0, 'successNum': 1, 'failNum': 0,
                    'otherNum': 0, 'allNum': 1}

        result, _, _, update_num = self.call(rows, count_side_effect=lambda task_id: dict(computed))

        self.assertEqual(computed, {key: result['taskList'][0][key] for key in computed})
        update_num.assert_called_once()
        saved = update_num.call_args.args[0]
        self.assertEqual([{'taskId': 1, 'taskNum': json.dumps(computed)}], saved)
        self.assertEqual({}, result['taskList'][0]['fileStats'])

    def test_bare_list_result_is_wrapped_with_both_aliases(self):
        rows = [task_row(1, run_time=1000, task_num=json.dumps({'allNum': 0, 'duration': 10}))]

        result, get_list, _, _ = self.call([rows[0]])

        get_list.assert_called_once_with({'id': 9})
        self.assertEqual({'allNum': 0, 'duration': 10, 'endTime': 1010},
                         {key: result['taskList'][0][key] for key in ('allNum', 'duration', 'endTime')})
        self.assertIs(result['taskList'], result['dataList'])


class GetJobListTests(TemporaryEnvironment):
    """jobService.getJobList attaches the aggregated lastTask summary."""

    @staticmethod
    def job(job_id):
        return {'id': job_id, 'remark': f'job-{job_id}', 'srcPath': '/src/', 'dstPath': '/dst/'}

    @staticmethod
    def latest(job_id, task_id, task_num, **overrides):
        row = {'id': task_id, 'jobId': job_id, 'status': 2, 'errMsg': None,
               'runTime': 100, 'createTime': 90, 'taskNum': task_num,
               'itemAllNum': 11, 'itemSuccessNum': 12, 'itemFailNum': 13, 'itemOtherNum': 14,
               'successFileNum': 15, 'successFileSize': 16, 'failFileSize': 17}
        row.update(overrides)
        return row

    def call(self, job_list, latest_tasks):
        patches = [
            mock.patch.object(jobService.jobMapper, 'getJobList', return_value=job_list),
            mock.patch.object(jobService.jobMapper, 'getLatestJobTaskList', return_value=latest_tasks),
        ]
        started = [patch.start() for patch in patches]
        try:
            result = jobService.getJobList({'pageSize': 10, 'pageNum': 1})
        finally:
            for patch in reversed(patches):
                patch.stop()
        return result, started[0], started[1]

    def test_last_task_is_attached_from_task_num_and_item_aggregates(self):
        task_num = json.dumps({'allNum': 3, 'successNum': 2, 'failNum': 1, 'otherNum': 0,
                               'duration': 60, 'endTime': 160})
        latest = self.latest(1, 101, task_num)

        result, get_list, latest_mock = self.call({'list': [self.job(1)], 'count': 1}, [latest])

        get_list.assert_called_once_with({'pageSize': 10, 'pageNum': 1})
        latest_mock.assert_called_once_with([1])
        last_task = result['jobList'][0]['lastTask']
        self.assertEqual(101, last_task['id'])
        self.assertEqual(1, last_task['jobId'])
        self.assertEqual(2, last_task['status'])
        self.assertEqual(100, last_task['runTime'])
        self.assertEqual(90, last_task['createTime'])
        self.assertIsNone(last_task['errMsg'])
        self.assertEqual(3, last_task['allNum'])
        self.assertEqual(2, last_task['successNum'])
        self.assertEqual(1, last_task['failNum'])
        self.assertEqual(0, last_task['otherNum'])
        self.assertEqual(60, last_task['duration'])
        self.assertEqual(160, last_task['endTime'])
        self.assertEqual(15, last_task['successFileNum'])
        self.assertEqual(16, last_task['successFileSize'])
        self.assertEqual(17, last_task['failFileSize'])
        self.assertEqual(1, result['count'])

    def test_job_without_tasks_gets_none(self):
        result, _, _ = self.call([self.job(1), self.job(2)], [])

        self.assertIsNone(result['jobList'][0]['lastTask'])
        self.assertIsNone(result['jobList'][1]['lastTask'])

    def test_broken_task_num_json_falls_back_to_item_counts(self):
        for task_num in ('not-json', '{"allNum": ', '[]', '"text"', None, ''):
            with self.subTest(task_num=task_num):
                latest = self.latest(1, 101, task_num)

                result, _, _ = self.call([self.job(1)], [latest])

                last_task = result['jobList'][0]['lastTask']
                self.assertEqual(11, last_task['allNum'])
                self.assertEqual(12, last_task['successNum'])
                self.assertEqual(13, last_task['failNum'])
                self.assertEqual(14, last_task['otherNum'])
                self.assertIsNone(last_task['duration'])
                self.assertIsNone(last_task['endTime'])

    def test_missing_aggregate_columns_default_to_zero(self):
        latest = {'id': 101, 'jobId': 1, 'status': 2, 'runTime': 100, 'createTime': 90,
                  'errMsg': None, 'taskNum': json.dumps({'allNum': 0})}

        result, _, _ = self.call([self.job(1)], [latest])

        last_task = result['jobList'][0]['lastTask']
        self.assertEqual(0, last_task['allNum'])
        self.assertEqual(0, last_task['successNum'])
        self.assertEqual(0, last_task['failNum'])
        self.assertEqual(0, last_task['otherNum'])
        self.assertEqual(0, last_task['successFileNum'])
        self.assertEqual(0, last_task['successFileSize'])
        self.assertEqual(0, last_task['failFileSize'])

    def test_job_list_and_data_list_aliases_are_returned(self):
        latest = [self.latest(1, 101, json.dumps({'allNum': 1})), self.latest(2, 202, None)]

        for payload in ({'list': [self.job(1), self.job(2)], 'count': 2},
                        [self.job(1), self.job(2)]):
            with self.subTest(payload_type=type(payload).__name__):
                result, _, _ = self.call(payload, latest)
                self.assertIs(result['jobList'], result['dataList'])
                self.assertEqual([1, 2], [job['id'] for job in result['jobList']])
                self.assertNotIn('list', result)
                self.assertEqual([101, 202], [job['lastTask']['id'] for job in result['jobList']])

    def test_empty_job_page_skips_the_latest_task_query_result(self):
        result, _, latest_mock = self.call({'list': [], 'count': 0}, [])

        latest_mock.assert_called_once_with([])
        self.assertEqual([], result['jobList'])
        self.assertEqual([], result['dataList'])
        self.assertEqual(0, result['count'])


class SourceSnapshotSchemaTests(TemporaryEnvironment):
    """Snapshot schema creation and migration against isolated SQLite files."""

    @staticmethod
    def columns(conn, table):
        return {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}

    def use_database(self, path):
        config.sysConfig['db']['dbname'] = str(path)

    def assert_snapshot_schema(self, conn):
        self.assertIn('sourceMode', self.columns(conn, 'job'))
        self.assertTrue({'jobId', 'initialized', 'scanTime', 'entryCount', 'fullScanTime', 'identity'}
                        <= self.columns(conn, 'job_source_snapshot_meta'))
        self.assertTrue({'jobId', 'path', 'isDir', 'size', 'fingerprint'}
                        <= self.columns(conn, 'job_source_snapshot'))

    def test_fresh_schema_and_repeated_init_preserve_snapshot_data(self):
        db_path = Path(self.temp_dir.name) / 'fresh-snapshot.db'
        self.use_database(db_path)
        sqlInit.init_sql()
        with sqlite3.connect(db_path) as conn:
            self.assert_snapshot_schema(conn)
            conn.execute("insert into job (id, srcPath, dstPath, method) values (1, '/src/', '/dst/', 0)")
            conn.execute("insert into job_source_snapshot_meta "
                         "(jobId, initialized, scanTime, entryCount, fullScanTime, identity) "
                         "values (1, 1, 100, 1, 90, 'fixture-identity')")
            conn.execute("insert into job_source_snapshot "
                         "(jobId, path, isDir, size, fingerprint) values (1, 'movie.mkv', 0, 12, 'fp-1')")
        sqlInit.init_sql()
        with sqlite3.connect(db_path) as conn:
            self.assert_snapshot_schema(conn)
            self.assertEqual(0, conn.execute('select sourceMode from job where id=1').fetchone()[0])
            self.assertEqual((1, 100, 1, 90, 'fixture-identity'), conn.execute(
                'select initialized, scanTime, entryCount, fullScanTime, identity '
                'from job_source_snapshot_meta where jobId=1').fetchone())
            self.assertEqual(('movie.mkv', 12, 'fp-1'), conn.execute(
                'select path, size, fingerprint from job_source_snapshot where jobId=1').fetchone())

    def test_260729_schema_migrates_idempotently_without_losing_job_or_snapshot_rows(self):
        db_path = Path(self.temp_dir.name) / 'legacy-260729.db'
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
                create table user_list(id integer primary key, userName text, passwd text, sqlVersion integer);
                insert into user_list values(1, 'admin', 'fixture-hash', 260729);
                create table job(id integer primary key, srcPath text, dstPath text, method integer);
                insert into job values(7, '/legacy-src/', '/legacy-dst/', 1);
            """)
        self.use_database(db_path)
        sqlInit.init_sql()
        with sqlite3.connect(db_path) as conn:
            self.assert_snapshot_schema(conn)
            self.assertEqual(sqlInit.SCHEMA_VERSION, conn.execute('select sqlVersion from user_list').fetchone()[0])
            self.assertEqual(('/legacy-src/', '/legacy-dst/', 1, 0), conn.execute(
                'select srcPath, dstPath, method, sourceMode from job where id=7').fetchone())
            conn.execute("insert into job_source_snapshot_meta (jobId, initialized, scanTime, entryCount, "
                         "fullScanTime, identity) values (7, 1, 200, 1, 150, 'legacy-identity')")
            conn.execute("insert into job_source_snapshot "
                         "(jobId, path, isDir, size, fingerprint) values (7, 'legacy.mkv', 0, 21, 'legacy-fp')")
        sqlInit.init_sql()
        with sqlite3.connect(db_path) as conn:
            self.assert_snapshot_schema(conn)
            self.assertEqual(sqlInit.SCHEMA_VERSION, conn.execute('select sqlVersion from user_list').fetchone()[0])
            self.assertEqual(('legacy.mkv', 21, 'legacy-fp'), conn.execute(
                'select path, size, fingerprint from job_source_snapshot where jobId=7').fetchone())
            self.assertEqual((1, 200, 1, 150, 'legacy-identity'), conn.execute(
                'select initialized, scanTime, entryCount, fullScanTime, identity '
                'from job_source_snapshot_meta where jobId=7').fetchone())


class SnapshotTestBase(TemporaryDatabaseTest):
    """Mapper and sync behavior with temporary SQLite and mocked OpenList listings."""

    def setUp(self):
        super().setUp()
        self.get_config_patch = mock.patch.object(jobClient, 'getConfig', return_value=config.sysConfig)
        self.get_config_patch.start()

    def tearDown(self):
        self.get_config_patch.stop()
        super().tearDown()

    @staticmethod
    def job(job_id=31, src='/src/', dst='/dst/', method=0, source_mode=1):
        return {
            'id': job_id, 'enable': 1, 'remark': 'snapshot test', 'srcPath': src, 'dstPath': dst,
            'openlistId': 3, 'useCacheT': 0, 'scanIntervalT': 0, 'useCacheS': 0,
            'scanIntervalS': 0, 'method': method, 'sourceMode': source_mode, 'interval': 60,
            'isCron': 0, 'year': None, 'month': None, 'day': None, 'week': None,
            'day_of_week': None, 'hour': None, 'minute': None, 'second': None,
            'start_date': None, 'end_date': None, 'exclude': None,
            'minFileSize': None, 'maxFileSize': None,
        }

    def persist_job(self, job):
        fields = tuple(job)
        with self.connect() as conn:
            conn.execute(f"insert into job ({', '.join(fields)}) "
                         f"values ({', '.join('?' for _ in fields)})", tuple(job[key] for key in fields))

    def seed_snapshot(self, job, entries, full_scan=True, global_exclude=None):
        identity = jobMapper.sourceSnapshotIdentity(job, global_exclude)
        jobMapper.replaceSourceSnapshot(job['id'], entries, identity, full_scan)
        return identity

    def make_task(self, job):
        task = object.__new__(jobClient.JobTask)
        task.taskId = 700
        task.job = dict(job)
        task.openlistClient = mock.Mock()
        task.moveGroups = {}
        task.moveLock = __import__('threading').RLock()
        task.moveScanMetadata = {}
        task.targetScanMetadata = {}
        task.finish = []
        task.pendingTargetDeletes = []
        task.doing = {}
        task.waiting = []
        task.breakFlag = False
        task.scanFailed = False
        task.sourceScanAttempted = False
        task.sourceScanFailed = False
        task.sourceSnapshot = {}
        task.isRetry = False
        task.sourceSnapshotIdentity = None
        task.fullCompare = True
        task.movedSourcePaths = set()
        task.previousSourceSnapshot = None
        return task

    def mock_listings(self, task, listings, details=None, abort_source=False):
        details = details or {}
        calls = []

        def list_dir(path, first_dst, spec, root_path, isSrc=True, ignoreError=False, forceRefresh=False):
            calls.append((path, isSrc))
            value = listings[path]
            if isinstance(value, BaseException):
                raise value
            if isSrc:
                task.sourceScanAttempted = True
                task.recordSourceEntries(path, root_path, value, details.get(path, {}))
                if task.job.get('method') == 2:
                    for name, detail in details.get(path, {}).items():
                        if not name.endswith('/'):
                            task.moveScanMetadata[task._moveGroupKey(path, name)] = detail
                if abort_source:
                    task.breakFlag = True
            return value

        task.listDir = mock.Mock(side_effect=list_dir)
        return calls


class SourceSnapshotDatabaseTests(SnapshotTestBase):
    def test_streamed_replace_keeps_last_duplicate_and_rolls_back_a_late_bad_row(self):
        job = self.job()
        self.persist_job(job)
        row = {'path': 'file', 'isDir': False, 'size': 1}
        identity = self.seed_snapshot(job, [row, dict(row, size=2)])
        before = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(1, before['meta']['entryCount'])
        self.assertEqual(2, before['entries'][0]['size'])

        with self.connect() as conn:
            def entries():
                yield dict(row, path='new')
                self.assertEqual([('new',)], conn.execute(
                    'select path from job_source_snapshot where jobId=?', (job['id'],)).fetchall())
                yield dict(row, path='../invalid')

            with self.assertRaises(ValueError):
                jobMapper.replaceSourceSnapshot.__wrapped__(conn, job['id'], entries(), identity, True)
        self.assertEqual(before, jobMapper.getSourceSnapshot(job['id']))

    def test_mapper_identity_mismatch_rolls_back_entries_and_meta(self):
        job = self.job()
        self.persist_job(job)
        identity = self.seed_snapshot(job, [
            {'path': 'old.mkv', 'isDir': False, 'size': 10, 'fingerprint': 'old-fp'},
        ])
        with self.connect() as conn:
            conn.execute("insert into system_config (key, value) values ('global_exclude', '*.tmp')")
        with self.assertRaises(Exception):
            jobMapper.replaceSourceSnapshot(job['id'], [
                {'path': 'new.mkv', 'isDir': False, 'size': 20, 'fingerprint': 'new-fp'},
            ], identity, True)
        stored = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(['old.mkv'], [entry['path'] for entry in stored['entries']])
        self.assertEqual(jobMapper._source_snapshot_identity_json(identity), stored['meta']['identity'])
        self.assertEqual(1, stored['meta']['initialized'])

    def test_incremental_replace_preserves_full_scan_time_and_clear_removes_snapshot(self):
        job = self.job()
        self.persist_job(job)
        identity = self.seed_snapshot(job, [
            {'path': 'old.mkv', 'isDir': False, 'size': 10, 'fingerprint': 'old-fp'},
        ])
        before = jobMapper.getSourceSnapshot(job['id'])
        jobMapper.replaceSourceSnapshot(job['id'], [
            {'path': 'new.mkv', 'isDir': False, 'size': 11, 'fingerprint': 'new-fp'},
        ], identity, False)
        after = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(before['meta']['fullScanTime'], after['meta']['fullScanTime'])
        self.assertEqual(['new.mkv'], [entry['path'] for entry in after['entries']])
        jobMapper.clearSourceSnapshot(job['id'])
        cleared = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual([], cleared['entries'])
        self.assertEqual(0, cleared['meta']['initialized'])

    def test_job_identity_change_clears_old_snapshot_atomically(self):
        job = self.job(job_id=32)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'old.mkv', 'isDir': False, 'size': 10}])
        jobMapper.updateJob(dict(job, srcPath='/new-src/'))
        stored = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual([], stored['entries'])
        self.assertEqual(0, stored['meta']['initialized'])

    def test_source_mode_zero_prewarms_snapshot_using_full_scan(self):
        job = self.job(source_mode=0)
        self.persist_job(job)
        task = self.make_task(job)
        calls = self.mock_listings(task, {'/src/': {'movie.mkv': 12}, '/dst/': {'movie.mkv': 12}}, {
            '/src/': {'movie.mkv': {'is_dir': False, 'size': 12, 'fingerprint': 'fp-12'}},
        })
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
            task.commitSourceSnapshot()
        self.assertTrue(task.fullCompare)
        self.assertIn(('/dst/', False), calls)
        stored = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(1, stored['meta']['initialized'])
        self.assertIsNotNone(stored['meta']['fullScanTime'])
        self.assertEqual('fp-12', stored['entries'][0]['fingerprint'])

    def test_source_mode_one_without_snapshot_starts_with_full_scan(self):
        job = self.job(job_id=33, source_mode=1)
        self.persist_job(job)
        task = self.make_task(job)
        calls = self.mock_listings(task, {'/src/': {'movie.mkv': 12}, '/dst/': {'movie.mkv': 12}}, {
            '/src/': {'movie.mkv': {'is_dir': False, 'size': 12, 'fingerprint': 'fp-12'}},
        })
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
        self.assertTrue(task.fullCompare)
        self.assertIn(('/dst/', False), calls)

    def test_initialized_not_due_incremental_scan_does_not_scan_target(self):
        job = self.job(job_id=34)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'movie.mkv', 'isDir': False, 'size': 12, 'fingerprint': 'fp'}])
        task = self.make_task(job)
        calls = self.mock_listings(task, {'/src/': {'movie.mkv': 12}}, {
            '/src/': {'movie.mkv': {'is_dir': False, 'size': 12, 'fingerprint': 'fp'}},
        })
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
            task.commitSourceSnapshot()
        self.assertFalse(task.fullCompare)
        self.assertEqual([('/src/', True)], calls)

    def test_same_size_fingerprint_change_is_copied_incrementally(self):
        job = self.job(job_id=35)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'movie.mkv', 'isDir': False, 'size': 12, 'fingerprint': 'old'}])
        task = self.make_task(job)
        task.copyFile = mock.Mock()
        self.mock_listings(task, {'/src/': {'movie.mkv': 12}, '/': {'dst/': {}}}, {
            '/src/': {'movie.mkv': {'is_dir': False, 'size': 12, 'fingerprint': 'new'}},
        })
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
        task.copyFile.assert_called_once_with('/src/', '/dst/', 'movie.mkv', 12)
        self.assertFalse(task.fullCompare)

    def test_source_scan_failure_and_abort_never_commit_snapshot(self):
        for aborted in (False, True):
            with self.subTest(aborted=aborted):
                job = self.job(job_id=36 if aborted else 37, src='/src-abort/' if aborted else '/src-fail/')
                self.persist_job(job)
                task = self.make_task(job)
                entries = {'/src/': {'movie.mkv': 12} if aborted else RuntimeError('source failed')}
                self.mock_listings(task, entries, {'/src/': {}}
                                   , abort_source=aborted)
                with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None), \
                        mock.patch.object(jobClient.jobMapper, 'replaceSourceSnapshot') as replace_mock:
                    task.sync()
                    task.commitSourceSnapshot()
                self.assertTrue(task.scanFailed)
                replace_mock.assert_not_called()
                self.assertEqual(0, jobMapper.getSourceSnapshot(job['id'])['meta']['initialized'])

    def test_global_exclude_src_path_and_method_changes_force_full_compare(self):
        for change in ('globalExclude', 'srcPath', 'method'):
            with self.subTest(change=change):
                job_id = {'globalExclude': 38, 'srcPath': 39, 'method': 40}[change]
                job = self.job(job_id=job_id, src=f'/src-{job_id}/', method=1)
                self.persist_job(job)
                old_identity = jobMapper.sourceSnapshotIdentity(job, None)
                changed = dict(job, srcPath=f'/changed-src-{job_id}/') if change == 'srcPath' else dict(job)
                if change == 'method':
                    changed['method'] = 0
                global_exclude = '*.tmp' if change == 'globalExclude' else None
                task = self.make_task(changed)
                task.syncWithHave = mock.Mock()
                task.syncFromSourceSnapshot = mock.Mock()
                stored = {'meta': {'initialized': 1, 'identity':
                                   jobMapper._source_snapshot_identity_json(old_identity),
                                   'fullScanTime': int(time.time())},
                          'entries': [{'path': 'stale.mkv', 'isDir': 0, 'size': 10}]}
                with mock.patch.object(jobClient.configService, 'getGlobalExclude',
                                       return_value=global_exclude), \
                        mock.patch.object(jobClient.jobMapper, 'getSourceSnapshot', return_value=stored):
                    task.sync()
                self.assertTrue(task.fullCompare)
                self.assertIsNone(task.previousSourceSnapshot)
                task.syncWithHave.assert_called_once()
                task.syncFromSourceSnapshot.assert_not_called()
                self.assertEqual([], task.pendingTargetDeletes)

    def test_empty_source_protects_target_and_does_not_commit(self):
        job = self.job(job_id=41, method=1)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'keep.mkv', 'isDir': False, 'size': 10}])
        task = self.make_task(job)
        self.mock_listings(task, {'/src/': {}}, {'/src/': {}})
        task.delFile = mock.Mock()
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None), \
                mock.patch.object(jobClient.jobMapper, 'replaceSourceSnapshot') as replace_mock:
            task.sync()
            task.commitSourceSnapshot()
        task.delFile.assert_not_called()
        replace_mock.assert_not_called()
        self.assertTrue(task.scanFailed)
        self.assertIn('source tree became empty', task.finish[-1]['errMsg'])
        self.assertEqual(['keep.mkv'], [row['path'] for row in jobMapper.getSourceSnapshot(job['id'])['entries']])

    def test_method_two_removed_entries_do_not_delete_targets_and_are_removed_from_snapshot(self):
        job = self.job(job_id=42, method=2)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'removed.mkv', 'isDir': False, 'size': 10}])
        task = self.make_task(job)
        self.mock_listings(task, {'/src/': {}}, {'/src/': {}})
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
            task.finalizeMoves()
            task.commitSourceSnapshot()
        task.openlistClient.deleteFile.assert_not_called()
        self.assertEqual([], jobMapper.getSourceSnapshot(job['id'])['entries'])

    def test_successful_method_two_move_cleans_source_entry_from_committed_snapshot(self):
        job = self.job(job_id=43, method=2)
        self.persist_job(job)
        self.seed_snapshot(job, [{'path': 'moved.mkv', 'isDir': False, 'size': 10,
                                  'fingerprint': json.dumps(['digest', 'sha256', 'a' * 64], separators=(',', ':'))}])
        task = self.make_task(job)
        task.openlistClient.fileInfo.return_value = {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
        self.mock_listings(task, {'/src/': {'moved.mkv': 10}, '/dst/': {'moved.mkv': 10}}, {
            '/src/': {'moved.mkv': {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}},
        })
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None):
            task.sync()
            task.finalizeMoves()
            task.commitSourceSnapshot()
        task.openlistClient.deleteFile.assert_called_once_with('/src/', ['moved.mkv'], 0)
        self.assertNotIn('moved.mkv', [row['path'] for row in jobMapper.getSourceSnapshot(job['id'])['entries']])


class SnapshotCheckpointTests(SnapshotTestBase):
    def test_checkpoint_advances_file_and_parent_without_resetting_full_scan_time(self):
        job = self.job(job_id=51, src='/src/')
        self.persist_job(job)
        identity = self.seed_snapshot(job, [
            {'path': 'old.mkv', 'isDir': False, 'size': 10},
        ])
        before = jobMapper.getSourceSnapshot(job['id'])['meta']['fullScanTime']
        jobMapper.checkpointSourceFile(job['id'],
                                       {'path': 'sub/new.mkv', 'isDir': False, 'size': 20,
                                        'fingerprint': 'new-fp'}, identity,
                                       directories=[{'path': 'sub', 'isDir': True}])
        stored = jobMapper.getSourceSnapshot(job['id'])
        by_path = {entry['path']: entry for entry in stored['entries']}
        self.assertEqual(20, by_path['sub/new.mkv']['size'])
        self.assertTrue(by_path['sub']['isDir'])
        self.assertEqual(before, stored['meta']['fullScanTime'])
        self.assertEqual(1, stored['meta']['initialized'])

    def test_checkpoint_rolls_back_on_identity_mismatch(self):
        job = self.job(job_id=52, src='/src/')
        self.persist_job(job)
        identity = self.seed_snapshot(job, [{'path': 'keep.mkv', 'isDir': False, 'size': 10}])
        with self.assertRaises(Exception):
            jobMapper.checkpointSourceFile(job['id'],
                                           {'path': 'new.mkv', 'isDir': False, 'size': 1},
                                           dict(identity, srcPath='/other/'))
        stored = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(['keep.mkv'], [entry['path'] for entry in stored['entries']])

    def test_checkpoint_file_replaces_old_directory_subtree(self):
        job = self.job(job_id=53, src='/src/')
        self.persist_job(job)
        identity = self.seed_snapshot(job, [
            {'path': 'node', 'isDir': True},
            {'path': 'node/old.mkv', 'isDir': False, 'size': 10},
        ])
        jobMapper.checkpointSourceFile(job['id'],
                                       {'path': 'node', 'isDir': False, 'size': 30}, identity)
        stored = jobMapper.getSourceSnapshot(job['id'])
        self.assertEqual(['node'], [entry['path'] for entry in stored['entries']])
        self.assertEqual(0, stored['entries'][0]['isDir'])


class SnapshotCheckpointTaskTests(SnapshotTestBase):
    def make_checkpoint_task(self, job, identity, entries):
        task = self.make_task(job)
        task.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(job, None)
        task.sourceSnapshot = {entry['path']: entry for entry in entries}
        task.deliveredSourceFiles = {}
        task.deliveredLock = __import__('threading').RLock()
        return task

    def test_checkpoint_waits_for_every_target(self):
        job = self.job(job_id=54, src='/src/', dst='/dst1/:/dst2/', method=0)
        task = self.make_checkpoint_task(job, None, [
            {'path': 'sub/file.mkv', 'isDir': False, 'size': 10},
            {'path': 'sub', 'isDir': True},
        ])
        with mock.patch.object(jobClient.jobMapper, 'checkpointSourceFile') as checkpoint:
            task.checkpointSourceFile('/src/sub/', '/dst1/sub/', 'file.mkv')
            checkpoint.assert_not_called()
            task.checkpointSourceFile('/src/sub/', '/dst2/sub/', 'file.mkv')
            checkpoint.assert_called_once()
            self.assertEqual({}, task.deliveredSourceFiles)
            args = checkpoint.call_args.args
            self.assertEqual('sub/file.mkv', args[1]['path'])
            self.assertEqual(['sub'], [row['path'] for row in args[3]])

    def test_checkpoint_skips_modes_or_states_that_must_not_advance(self):
        job = self.job(job_id=55, src='/src/', dst='/dst/', method=0, source_mode=0)
        task = self.make_checkpoint_task(job, None, [])
        with mock.patch.object(jobClient.jobMapper, 'checkpointSourceFile') as checkpoint:
            task.checkpointSourceFile('/src/', '/dst/', 'file.mkv')
        checkpoint.assert_not_called()
        job = self.job(job_id=56, src='/src/', dst='/dst/', method=0)
        task = self.make_checkpoint_task(job, None, [{'path': 'file.mkv', 'isDir': False, 'size': 1}])
        task.scanFailed = True
        with mock.patch.object(jobClient.jobMapper, 'checkpointSourceFile') as checkpoint:
            task.checkpointSourceFile('/src/', '/dst/', 'file.mkv')
        checkpoint.assert_not_called()

    def test_copy_completion_calls_checkpoint(self):
        item = object.__new__(jobClient.CopyItem)
        item.copyType = 0
        item.moveKey = None
        item.status = 2
        item.errMsg = None
        item.srcPath = '/src/'
        item.dstPath = '/dst/'
        item.fileName = 'file.mkv'
        item.fileSize = 1
        item.openlistTaskId = None
        item.createTime = 1
        item.doingKey = None
        item.jobTask = SimpleNamespace(copyHook=mock.Mock(), checkpointSourceFile=mock.Mock(), doing={})
        item.endIt()
        item.jobTask.checkpointSourceFile.assert_called_once_with('/src/', '/dst/', 'file.mkv')


class PathAndConcurrencyTests(TemporaryEnvironment):
    def test_overlapping_paths_are_rejected_and_do_not_scan(self):
        for source, destinations in (
                ('/src/', ['/src/']),
                ('/src/', ['/src/child/']),
                ('/src/child/', ['/src/']),
                ('/src/', ['/dst/', '/dst/']),
                ('/src/', ['/dst/', '/dst/child/'])):
            with self.subTest(source=source, destinations=destinations):
                with self.assertRaises(Exception):
                    jobClient.JobTask.validateVirtualPaths(source, destinations)
        source, destinations = jobClient.JobTask.validateVirtualPaths('/src/', ['/dst1/', '/dst2/'])
        self.assertEqual('/src/', source)
        self.assertEqual(['/dst1/', '/dst2/'], destinations)

    def test_copy_limit_is_bounded(self):
        limiter = jobClient.CopyLimiter(2)
        self.assertTrue(limiter.tryAcquire())
        self.assertTrue(limiter.tryAcquire())
        self.assertFalse(limiter.tryAcquire())
        limiter.release()
        self.assertTrue(limiter.tryAcquire())
        limiter.configure(1)
        self.assertFalse(limiter.tryAcquire())
        limiter.release()
        self.assertFalse(limiter.tryAcquire())
        limiter.release()
        self.assertTrue(limiter.tryAcquire())

    def test_finish_run_releases_the_lock(self):
        client = object.__new__(jobClient.JobClient)
        client.runLock = __import__('threading').Lock()
        client.jobDoing = True
        client.currentJobTask = object()
        self.assertTrue(client.runLock.acquire(False))
        client.finishRun(client.currentJobTask)
        self.assertFalse(client.runLock.locked())
        self.assertFalse(client.jobDoing)


class DestructiveDeleteIdentityTests(TemporaryEnvironment):
    def test_stale_global_exclude_blocks_queued_target_delete(self):
        sqlInit.init_sql()
        job = SourceSnapshotDatabaseTests.job(job_id=57, src='/src/', dst='/dst/', method=1, source_mode=0)
        fields = tuple(job)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(f"insert into job ({', '.join(fields)}) values ({', '.join('?' for _ in fields)})",
                         tuple(job[key] for key in fields))
        task = object.__new__(jobClient.JobTask)
        task.job = dict(job)
        task.taskId = 77
        task.breakFlag = False
        task.job['scanIntervalT'] = 0
        task.finish = []
        task.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(job, None)
        task.openlistClient = mock.Mock()
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value='*.private'):
            task.delFile('/dst/', 'stale.mkv', 10)
        task.openlistClient.deleteFile.assert_not_called()
        self.assertEqual(7, task.finish[0]['status'])
        self.assertIn('configuration changed', task.finish[0]['errMsg'])


class MoveCleanupTests(SnapshotTestBase):
    def setUp(self):
        super().setUp()
        job = self.job(method=2, dst='/a/:/b/')
        self.persist_job(job)
        self.task = self.make_task(job)
        self.task.sourceScanAttempted = self.task.scanFinish = True
        self.task.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(job, None)
        self.task.openlistClient.rmdirIfEmpty.return_value = True
        self.task.openlistClient.fileInfo.return_value = {'size': 4, 'is_dir': False, 'sha1': 'c' * 40}

    def moved_file(self, relative, failed=False):
        task = self.task
        parts = relative.split('/')
        for depth in range(1, len(parts)):
            path = '/'.join(parts[:depth])
            task.sourceSnapshot[path] = {'path': path, 'isDir': 1, 'size': None}
        task.sourceSnapshot[relative] = {'path': relative, 'isDir': 0, 'size': 4}
        src, name = task.entryLocation('/src/', relative)
        task.moveScanMetadata[(src, name)] = task.openlistClient.fileInfo.return_value
        for target in ('/a/', '/b/'):
            dst, _ = task.entryLocation(target, relative)
            key, _ = task._registerMoveTarget(src, dst, name, 4)
            status = 7 if failed and target == '/b/' else 2
            task.recordMoveCopy(key, dst, status, None, src, name, 4, None, 1)

    def test_nested_cleanup_once_and_snapshot_matches_source(self):
        self.moved_file('season/part/episode')
        self.moved_file('at-root')
        self.task.sourceSnapshot['old-empty'] = {'path': 'old-empty', 'isDir': 1, 'size': None}
        self.task.finalizeMoves()
        self.task.finalizeMoves()
        remote = self.task.openlistClient
        self.assertEqual([mock.call('/src/season/part'), mock.call('/src/season')], remote.rmdirIfEmpty.call_args_list)
        self.assertEqual([mock.call('/src/season/part/', ['episode'], 0), mock.call('/src/', ['at-root'], 0)],
                         remote.deleteFile.call_args_list)
        self.task.commitSourceSnapshot()
        self.assertEqual(['old-empty'], [e['path'] for e in jobMapper.getSourceSnapshot(self.task.job['id'])['entries']])
        self.assertEqual([2, 2], [i['status'] for i in self.task.finish if i['isPath']])

    def test_known_retained_and_failed_items_keep_their_ancestors(self):
        self.moved_file('sized/moved')
        self.task.sourceSnapshot['sized/filtered'] = {'path': 'sized/filtered', 'isDir': 0, 'size': 1}
        self.moved_file('partial/moved')
        self.moved_file('partial/failed', failed=True)
        self.moved_file('with-branch/moved')
        self.task.sourceSnapshot['with-branch/empty'] = {'path': 'with-branch/empty', 'isDir': 1, 'size': None}
        self.moved_file('outside/moved')
        self.task.finalizeMoves()
        self.task.openlistClient.rmdirIfEmpty.assert_called_once_with('/src/outside')
        self.assertNotIn('partial/failed', self.task.movedSourcePaths)

    def test_hidden_file_added_before_rmdir_protects_directory_and_ancestors(self):
        import errno
        self.moved_file('series/part/episode')
        disk = Path(self.temp_dir.name)
        directory = disk / 'src/series/part'
        directory.mkdir(parents=True)
        def final_rmdir(path):
            (directory / '.new').write_bytes(b'keep')
            try:
                (disk / path.lstrip('/')).rmdir()
            except OSError as exc:
                if exc.errno == errno.ENOTEMPTY:
                    return False
                raise
            return True
        self.task.openlistClient.rmdirIfEmpty.side_effect = final_rmdir
        self.task.finalizeMoves()
        self.task.openlistClient.rmdirIfEmpty.assert_called_once_with('/src/series/part')
        self.task.openlistClient.deleteFile.assert_called_once_with('/src/series/part/', ['episode'], 0)
        self.assertEqual(b'keep', (directory / '.new').read_bytes())
        self.assertIn('series', self.task.sourceSnapshot)

    def test_regular_openlist_never_recursively_deletes_a_source_directory(self):
        from service.openlist.openlistClient import OpenListClient
        self.moved_file('series/episode')
        remote = mock.Mock(spec=OpenListClient)
        remote.fileInfo.return_value = self.task.openlistClient.fileInfo.return_value
        remote.fileListApi.return_value = {}  # Even apparent emptiness is not enough.
        self.task.openlistClient = remote
        self.task.finalizeMoves()
        remote.deleteFile.assert_called_once_with('/src/series/', ['episode'], 0)
        self.assertIn('series', self.task.sourceSnapshot)
        self.assertFalse(any(row['isPath'] for row in self.task.finish))

    def test_ambiguous_listing_records_failure_without_advancing_snapshot(self):
        self.moved_file('series/disc/episode')
        self.task.openlistClient.rmdirIfEmpty.side_effect = OSError('storage unavailable')
        self.task.finalizeMoves()
        self.task.openlistClient.deleteFile.assert_called_once_with('/src/series/disc/', ['episode'], 0)
        self.assertEqual(7, self.task.finish[-1]['status'])
        self.task.commitSourceSnapshot()
        self.assertEqual(0, jobMapper.getSourceSnapshot(self.task.job['id'])['meta']['initialized'])

    def test_file_retry_never_cleans_directories(self):
        self.moved_file('series/episode')
        self.task.isRetry = True
        self.task.finalizeMoves()
        self.task.openlistClient.rmdirIfEmpty.assert_not_called()

    def test_cancellation_before_directory_cleanup_retains_directory(self):
        self.moved_file('series/episode')
        self.task.openlistClient.deleteFile.side_effect = lambda *_: self.task.requestBreak()
        self.task.finalizeMoves()
        self.task.openlistClient.rmdirIfEmpty.assert_not_called()
        self.task.openlistClient.deleteFile.assert_called_once_with('/src/series/', ['episode'], 0)
        self.assertIn('series', self.task.sourceSnapshot)


class FileRetryTests(SnapshotTestBase):
    def test_failed_item_query_returns_only_eligible_failed_files(self):
        with self.connect() as conn:
            conn.execute("insert into job (id, enable, srcPath, dstPath, method, interval, isCron) "
                         "values (81, 1, '/src/', '/dst/', 1, 60, 0)")
            conn.execute("insert into job_task (id, jobId, status) values (82, 81, 3)")
            conn.execute("insert into job_task_item (id,taskId,isPath,fileName,type,status) "
                         "values (1,82,0,'copy.mkv',0,7),(2,82,0,'move.mkv',2,7),"
                         "(3,82,0,'done.mkv',0,2),(4,82,1,'directory',0,7),(5,82,0,'unknown',4,7)")
        items = jobMapper.getFailedJobTaskItems(82)
        self.assertEqual([1, 2], [item['id'] for item in items])
        self.assertEqual([2], [item['id'] for item in jobMapper.getFailedJobTaskItems(82, 2)])
        self.assertEqual([], jobMapper.getFailedJobTaskItems(82, 3))

    def test_copy_retry_uses_fresh_source_size_and_fingerprint(self):
        job = self.job(job_id=83, method=0, source_mode=1)
        self.persist_job(job)
        task = self.make_task(job)
        task.copyFile = mock.Mock()
        task.openlistClient.fileInfo.return_value = {
            'is_dir': False, 'size': 12, 'sha256': 'c' * 64,
        }
        task.retryOneItem({'type': 0, 'srcPath': '/src/', 'dstPath': '/dst/',
                           'fileName': 'movie.mkv', 'fileSize': 10}, '/src/', ['/dst/'], None)
        task.copyFile.assert_called_once_with('/src/', '/dst/', 'movie.mkv', 12)
        entry = task.sourceSnapshot['movie.mkv']
        self.assertEqual(12, entry['size'])
        self.assertIn('c' * 64, entry['fingerprint'])

    def test_move_retry_queues_every_destination_for_fresh_verification(self):
        job = self.job(job_id=84, method=2, dst='/dst1/:/dst2/')
        self.persist_job(job)
        task = self.make_task(job)
        task.copyFile = mock.Mock()
        task.openlistClient.fileInfo.return_value = {
            'is_dir': False, 'size': 5, 'sha256': 'c' * 64,
        }
        task.retryOneItem({'type': 2, 'srcPath': '/src/', 'dstPath': '/dst1/',
                           'fileName': 'movie.mkv', 'fileSize': 5}, '/src/', ['/dst1/', '/dst2/'], None)
        self.assertEqual([
            mock.call('/src/', '/dst1/', 'movie.mkv', 5),
            mock.call('/src/', '/dst2/', 'movie.mkv', 5),
        ], task.copyFile.call_args_list)
        self.assertIn(('/src/', 'movie.mkv'), task.moveScanMetadata)

    def test_delete_retry_refuses_live_source_and_removes_only_matching_target(self):
        job = self.job(job_id=85, method=1)
        self.persist_job(job)
        task = self.make_task(job)
        task.delFile = mock.Mock()
        task.openlistClient.fileInfo.return_value = {'is_dir': False, 'size': 5}
        task.openlistClient.fileListApi.return_value = {'source.mkv': 5}
        with self.assertRaisesRegex(ValueError, 'Source file exists'):
            task.retryOneItem({'type': 1, 'srcPath': None, 'dstPath': '/dst/',
                               'fileName': 'source.mkv', 'fileSize': 5}, '/src/', ['/dst/'], None)
        task.delFile.assert_not_called()
        task.openlistClient.fileListApi.return_value = {'other.mkv': 1}
        task.openlistClient.fileInfo.side_effect = FileNotFoundError('404 not found')
        task.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(job, None)
        old = {'is_dir': False, 'size': 4, 'sha256': 'a' * 64}
        item = {'type': 1, 'dstPath': '/dst/', 'fileName': 'stale.mkv', 'fileSize': 4}
        task.openlistClient.fileListDetailApi.return_value = {'stale.mkv': old}
        with self.assertRaisesRegex(ValueError, 'cannot be verified'):
            task.retryOneItem(item, '/src/', ['/dst/'], None)
        item['deleteFingerprint'] = task.deleteFileFingerprint(old)
        task.openlistClient.fileListDetailApi.return_value = {'stale.mkv': dict(old, sha256='b' * 64)}
        with self.assertRaisesRegex(ValueError, 'cannot be verified'):
            task.retryOneItem(item, '/src/', ['/dst/'], None)
        task.delFile.assert_not_called()
        task.openlistClient.fileListDetailApi.return_value = {'stale.mkv': old}
        task.retryOneItem(item, '/src/', ['/dst/'], None)
        task.delFile.assert_called_once_with('/dst/', 'stale.mkv', 4)

    def test_job_client_retry_acquires_existing_run_lock(self):
        client = object.__new__(jobClient.JobClient)
        client.jobId = 86
        client.job = {'enable': 1}
        client.runLock = __import__('threading').Lock()
        client.jobDoing = False
        client.currentJobTask = None
        rows = [{'id': 1}, {'id': 2}]
        with mock.patch.object(jobClient.jobMapper, 'claimRetryItems', return_value=(87, rows)), \
                mock.patch.object(jobClient, 'JobTask') as task_class:
            result = client.retryFiles(rows)
        self.assertEqual({'id': 87, 'count': 2}, result)
        self.assertTrue(client.runLock.locked())
        task_class.assert_called_once_with(87, client, retryItems=rows)
        client.finishRun()

    def test_job_service_retry_files_validates_task_status(self):
        with self.connect() as conn:
            conn.execute("insert into job (id, enable) values (88, 1)")
            conn.execute("insert into job_task (id, jobId, status) values (89, 88, 1)") # Running
        with self.assertRaisesRegex(Exception, 'still running'):
            jobService.retryFiles(89)


if __name__ == '__main__':
    unittest.main()
