"""Atomicity regressions for retry claim and history persistence failures.

All SQL runs against the real production mapper and an isolated temporary
SQLite database; triggers inject deterministic mid-transaction failures.
"""
import sqlite3
from pathlib import Path

from mapper import jobMapper
from service.syncJob import jobClient  # noqa: F401 - assert production import provenance
import test_backend_stage2
from test_backend_stage2 import TemporaryDatabaseTest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class RetryTransactionFailureTests(TemporaryDatabaseTest):
    def test_claim_failure_rolls_back_created_task_and_all_item_claims(self):
        self.add_job(1)
        self.add_task(21, 1, status=3)
        self.add_item(21, 0, 7, 3, dst='/dst/one')
        self.add_item(21, 0, 7, 4, dst='/dst/two')
        candidates = jobMapper.getFailedJobTaskItems(21)
        self.assertEqual([1, 2], [row['id'] for row in candidates])

        with self.connect() as db:
            db.execute("""create trigger fail_second_claim
                         before update of retryTaskId on job_task_item
                         when old.id=2
                         begin select raise(abort, 'injected claim failure'); end""")

        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected claim failure'):
            jobMapper.claimRetryItems(1, candidates)

        with self.connect() as db:
            self.assertEqual(1, db.execute('select count(*) from job_task').fetchone()[0])
            self.assertEqual([(None, None, None), (None, None, None)], db.execute(
                'select retryTaskId,retryStatus,retryProgress from job_task_item order by id').fetchall())
            db.execute('drop trigger fail_second_claim')

        # Failure left every candidate eligible; the same selection can now be claimed.
        retry_task_id, claimed = jobMapper.claimRetryItems(1, candidates)
        self.assertIsNotNone(retry_task_id)
        self.assertEqual([1, 2], [row['id'] for row in claimed])
        with self.connect() as db:
            self.assertEqual(2, db.execute('select count(*) from job_task').fetchone()[0])
            self.assertEqual([(retry_task_id, 0, 0), (retry_task_id, 0, 0)], db.execute(
                'select retryTaskId,retryStatus,retryProgress from job_task_item order by id').fetchall())

    def test_history_insert_and_outcome_failure_roll_back_as_one_transaction(self):
        self.add_job(1)
        self.add_task(21, 1, status=3)
        self.add_task(30, 1, status=1)
        self.add_item(21, 0, 7, 3, dst='/dst/one')
        self.add_item(21, 0, 7, 4, dst='/dst/two')
        with self.connect() as db:
            db.execute('update job_task_item set retryTaskId=30,retryStatus=0,retryProgress=0')
            # The first outcome update succeeds; aborting the second must undo both
            # outcome publication and the history rows inserted earlier in the call.
            db.execute("""create trigger fail_second_outcome
                         before update of retryStatus on job_task_item
                         when old.id=2 and new.retryTaskId=30
                         begin select raise(abort, 'injected outcome failure'); end""")

        history = [
            {'taskId': 30, 'srcPath': '/src/', 'dstPath': '/dst/one', 'isPath': 0,
             'fileName': 'one-retry', 'fileSize': 3, 'type': 0, 'openlistTaskId': None,
             'status': 2, 'errMsg': None, 'originalItemId': 1},
            {'taskId': 30, 'srcPath': '/src/', 'dstPath': '/dst/two', 'isPath': 0,
             'fileName': 'two-retry', 'fileSize': 4, 'type': 0, 'openlistTaskId': None,
             'status': 7, 'errMsg': 'retry failed', 'originalItemId': 2},
        ]
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected outcome failure'):
            jobMapper.addJobTaskItemMany(history, retryTaskId=30)

        with self.connect() as db:
            self.assertEqual(2, db.execute('select count(*) from job_task_item').fetchone()[0])
            self.assertEqual([(30, 0, 0, None), (30, 0, 0, None)], db.execute(
                'select retryTaskId,retryStatus,retryProgress,retryErrMsg '
                'from job_task_item order by id').fetchall())
            db.execute('drop trigger fail_second_outcome')

        # With the fault removed, both history inserts and both outcomes commit.
        jobMapper.addJobTaskItemMany(history, retryTaskId=30)
        with self.connect() as db:
            self.assertEqual(4, db.execute('select count(*) from job_task_item').fetchone()[0])
            self.assertEqual([(2, 100, None), (7, 0, 'retry failed')], db.execute(
                'select retryStatus,retryProgress,retryErrMsg from job_task_item '
                'where id in (1,2) order by id').fetchall())
            self.assertEqual([(1, 2), (2, 7)], db.execute(
                'select originalItemId,status from job_task_item where taskId=30 '
                'order by originalItemId').fetchall())

    def test_test_fixture_and_production_modules_are_loaded_from_this_candidate(self):
        self.assertEqual(PROJECT_ROOT, Path(__file__).resolve().parents[1])
        self.assertEqual(PROJECT_ROOT / 'tests' / 'test_backend_stage2.py',
                         Path(test_backend_stage2.__file__).resolve())
        self.assertEqual(PROJECT_ROOT / 'mapper' / 'jobMapper.py', Path(jobMapper.__file__).resolve())
        self.assertEqual(PROJECT_ROOT / 'service' / 'syncJob' / 'jobClient.py', Path(jobClient.__file__).resolve())
