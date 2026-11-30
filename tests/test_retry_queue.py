"""Retry queue concurrency and idempotency checks without network services."""
import threading
import unittest
from unittest.mock import patch

from service.syncJob import jobClient
from service.syncJob.jobClient import JobTask


class RetryQueueTests(unittest.TestCase):
    def task(self, items):
        task = object.__new__(JobTask)
        task.retryItems = list(items)
        task.job, task.taskId, task.breakFlag = {'id': 2}, 7, False
        task.retryQueueLock = threading.Condition()
        task.retryOriginRows = {x['id']: x for x in items}
        claim = patch.object(jobClient.jobMapper, 'claimRetryItems', side_effect=lambda _, rows, tid: (tid, list({r['id']:r for r in rows}.values())))
        claim.start()
        self.addCleanup(claim.stop)
        task.retryQueueClosed = False
        task.retryItemIds = {item.get('id') for item in items}
        return task

    def test_append_deduplicates_original_ids_and_preserves_order(self):
        task = self.task([{'id': 1}, {'id': 2}])
        self.assertEqual(1, task.enqueueRetryItems([{'id': 2}, {'id': 3}, {'id': 3}]))
        self.assertEqual([1, 2, 3], [item['id'] for item in task.retryItems])
        self.assertEqual(0, task.enqueueRetryItems([{'id': 1}, {'id': 3}]))

    def test_close_and_append_are_atomic(self):
        task = self.task([])
        barrier = threading.Barrier(2)
        results = []

        def close_queue():
            barrier.wait()
            with task.retryQueueLock:
                task.retryQueueClosed = True

        def append_queue():
            barrier.wait()
            results.append(task.enqueueRetryItems([{'id': 9}]))

        closer = threading.Thread(target=close_queue)
        appender = threading.Thread(target=append_queue)
        closer.start()
        appender.start()
        closer.join(2)
        appender.join(2)
        self.assertFalse(closer.is_alive())
        self.assertFalse(appender.is_alive())
        if results[0] is None:
            self.assertEqual([], task.retryItems)
        else:
            self.assertEqual(1, results[0])
            self.assertEqual([9], [item['id'] for item in task.retryItems])

    def test_enqueue_after_close_is_rejected(self):
        task = self.task([])
        task.retryQueueClosed = True
        self.assertIsNone(task.enqueueRetryItems([{'id': 4}]))
        self.assertEqual([], task.retryItems)

    def test_job_client_merges_into_active_retry_but_not_normal_run(self):
        client = object.__new__(jobClient.JobClient)
        client.runLock = threading.Lock()
        client.runLock.acquire()
        client.currentJobTask = type('ActiveRetry', (), {
            'isRetry': True, 'taskId': 44,
            'enqueueRetryItems': lambda self, items: 1,
        })()
        self.assertEqual({'id': 44, 'count': 1}, client.retryFiles([{'id': 9}]))
        client.currentJobTask.isRetry = False
        with self.assertRaises(Exception):
            client.retryFiles([{'id': 10}])
        client.runLock.release()


if __name__ == '__main__':
    unittest.main()
