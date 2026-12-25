import threading
import unittest
import weakref
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from mapper import jobMapper
from service.syncJob import jobClient


class SyncMemoryTests(unittest.TestCase):
    def task(self):
        task = jobClient.JobTask.__new__(jobClient.JobTask)
        task.taskId = 9
        task.job = dict(id=8, method=0, srcPath='/src/', dstPath='/dst/', sourceMode=1,
                        useCacheS=0, useCacheT=0, scanIntervalS=0, scanIntervalT=0)
        task.openlistClient = mock.Mock()
        task.waiting, task.doing, task.finish = deque(), {}, []
        task.queueSpace = threading.Condition()
        task.createTime, task.firstSync = 10, 20
        task.isRetry = task.breakFlag = task.scanFinish = task.scanFailed = task.sourceScanFailed = False
        return task

    def test_copy_worker_construction_failure_is_recorded_and_removed(self):
        task = self.task()
        task.copyHook = mock.Mock()
        item = jobClient.CopyItem('/s/', '/d/', 'file', 1, 0, task)
        item.doingKey = 1
        task.doing[item.doingKey] = item
        limiter = mock.Mock()
        item.heldPermits = [limiter]
        with mock.patch.object(jobClient.threading, 'Thread', side_effect=MemoryError('thread allocation failed')):
            self.assertFalse(item.doByThread())
        self.assertEqual(7, item.status)
        self.assertNotIn(item.doingKey, task.doing)
        limiter.release.assert_called_once_with()
        task.copyHook.assert_called_once()
        self.assertEqual(7, task.copyHook.call_args.args[5])

    def test_paginated_selected_detail_keeps_count_and_page(self):
        task = self.task()
        for index in range(3):
            task.finish.append({
                'srcPath': '/s/', 'dstPath': '/d/', 'isPath': 0, 'fileName': str(index),
                'fileSize': 3, 'status': 2, 'type': 0, 'errMsg': None, 'createTime': index,
            })
        page = task.getCurrentByStatus(2, 2, 1)
        self.assertEqual(3, page['count'])
        self.assertEqual(['1'], [row['fileName'] for row in page['dataList']])

    def test_other_status_pagination_preserves_status_group_order(self):
        task = self.task()
        task.finish = [
            {'status': 4, 'fileSize': 1, 'createTime': 30, 'type': 0, 'fileName': 'four-late'},
            {'status': 3, 'fileSize': 1, 'createTime': 20, 'type': 0, 'fileName': 'three'},
            {'status': 4, 'fileSize': 1, 'createTime': 10, 'type': 0, 'fileName': 'four-early'},
        ]
        page = task.getCurrentByStatus(-1, 1, 3)
        self.assertEqual(3, page['count'])
        self.assertEqual(['four-early', 'four-late', 'three'], [row['fileName'] for row in page['dataList']])

    def test_progress_and_selected_detail_preserve_legacy_buckets_and_order(self):
        task = self.task()
        task.isRetry = True
        task.retryQueueLock = threading.Condition()
        task.retryItems = [dict(id=91, type=1, fileName='retry', fileSize=99, createTime=5)]
        task.copyFile('/s/', '/d/', 'waiting', 2)
        for key, started in [(1, 30), (2, 20)]:
            item = jobClient.CopyItem('/s/', '/d/', str(key), 3, 0, task)
            item.status, item.createTime = 1, started
            task.doing[key] = item
        # Summary and unrelated status queries must not need sort keys for successes.
        task.finish = [dict(status=2, type=0, fileSize=4, rapidUpload=1)] * 10000
        task.finish.extend(dict(status=status, fileSize=size, createTime=at, type=0)
                           for status, size, at in [(7, None, 50), (4, 1, 45), (3, 3, 10), (4, 2, 25)])
        result = task.getCurrent()
        self.assertEqual(dict(wait=2, running=2, success=10000, fail=1, other=3), result['num'])
        self.assertEqual(dict(wait=2, running=6, success=40000, fail=0, other=6), result['size'])
        self.assertEqual(40000, result['rapidUploadSize'])
        self.assertEqual(['2', '1'], [row['fileName'] for row in result['doingTask']])
        waiting = task.getCurrentByStatus(0)
        self.assertEqual(['retry', 'waiting'], [row['fileName'] for row in waiting])
        self.assertEqual(91, waiting[0]['originalItemId'])
        self.assertEqual([25, 45, 10], [row['createTime'] for row in task.getCurrentByStatus(-1)])
        self.assertEqual([], task.getCurrentByStatus(4))
        self.assertEqual([task.finish[-4]], task.getCurrentByStatus(7))
        self.assertNotIn('currentTasks', vars(task))

    def test_saturated_scanner_resumes_fifo_or_exits_on_cancel(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), mock.patch.object(jobClient, '_MAX_WAITING_COPY', 2):
                task = self.task()
                for name in ('a', 'b'):
                    task.copyFile('/s/', '/d/', name, 1)
                waiting = threading.Event()
                wait = task.queueSpace.wait

                def observed_wait(timeout=None):
                    waiting.set()
                    return wait(timeout)

                with mock.patch.object(task.queueSpace, 'wait', side_effect=observed_wait), ThreadPoolExecutor(1) as pool:
                    future = pool.submit(task.copyFile, '/s/', '/d/', 'c', 1)
                    try:
                        self.assertTrue(waiting.wait(2))
                        self.assertEqual(['a', 'b'], [item.fileName for item in task.waiting])
                        if cancel:
                            task.requestBreak()
                        else:
                            with task.queueSpace:
                                self.assertEqual('a', task.waiting.popleft().fileName)
                                task.queueSpace.notify()
                        future.result(2)
                    finally:
                        task.breakFlag = True
                        with task.queueSpace:
                            task.queueSpace.notify_all()
                self.assertEqual(['a', 'b'] if cancel else ['b', 'c'], [i.fileName for i in task.waiting])

    def test_incremental_scan_uses_one_index_released_before_transfers_finish(self):
        task = self.task()
        class Entries(list):
            pass

        refs = []
        def stored(_id):
            entries = Entries([dict(path='f', isDir=0, size=5)])
            refs.append(weakref.ref(entries))
            return {'meta': {'initialized': 1, 'identity': jobMapper._source_snapshot_identity_json(
                jobMapper.sourceSnapshotIdentity(task.job))}, 'entries': entries}

        def scan(*_args):
            self.assertIsNone(refs[0]())
            return True

        def plan(index, _destinations):
            self.assertIs(index, task.previousSourceSnapshot)
            self.assertEqual(5, index['f']['size'])

        with mock.patch.object(jobMapper, 'getSourceSnapshot', side_effect=stored), \
                mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None), \
                mock.patch.object(task, 'fullScanDue', return_value=False), \
                mock.patch.object(task, 'scanSourceTree', side_effect=scan), \
                mock.patch.object(task, 'syncFromSourceSnapshot', side_effect=plan) as planned:
            task.sync()
        planned.assert_called_once()
        self.assertFalse(task.scanFailed)
        self.assertIsNone(task.previousSourceSnapshot)

    def test_parent_file_listing_not_retained_while_descending(self):
        task = self.task()
        class Listing(dict):
            pass

        refs = []
        def list_dir(path, *_args, **_kwargs):
            if path == '/src/':
                listing = Listing({'file': 10, 'child/': {}})
                refs.append(weakref.ref(listing))
                return listing
            self.assertIsNone(refs[0]())
            return {}

        task.listDir = list_dir
        self.assertTrue(task.scanSourceTree('/src/', None, '/src/'))

    def test_external_copy_drops_raw_target_metadata_but_mirror_retains_it(self):
        task = self.task()
        detail = {'is_dir': False, 'size': 12, 'fingerprint': 'original'}
        task.openlistClient.fileListDetailApi.return_value = {'f': detail}
        task.targetScanMetadata = {}
        for method in (0, 1):
            task.job['method'] = method
            self.assertEqual({'f': 12}, task.listDir('/dst/', True, None, '/dst/', isSrc=False))
            if method == 0:
                self.assertEqual({}, task.targetScanMetadata)
            else:
                self.assertIs(task.targetScanMetadata['/dst/', 'f'], detail)
