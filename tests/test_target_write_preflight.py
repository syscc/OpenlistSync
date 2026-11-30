"""Destination safety contracts, exercised by real jobs against disposable local mounts."""
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import test_mirror_cleanup
from common import LNG
from mapper import jobMapper
from service.engine import engineService, taosyncClient
from service.storage.drivers.base import check_cancel
from service.storage.drivers.local import LocalDriver
from service.syncJob import jobClient


class TargetWritePreflightTests(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(LNG, 'sysLanguage', 'en'),
                      mock.patch.object(engineService, 'builtinTasks', {})):
            patch.start()
            self.addCleanup(patch.stop)
        # Reuse the temporary DB and mounts, not the mirror cleanup test cases.
        test_mirror_cleanup.MirrorCleanupTests.setUp(self)

    def configure(self, *, method=1, exclude=None, dst='/first/', max_size=None):
        with sqlite3.connect(self.db) as db:
            db.execute('update job set method=?, exclude=?, dstPath=?, maxFileSize=? where id=1',
                       (method, exclude, dst, max_size))

    def run_job(self, owner=None):
        owner = owner or jobClient.JobClient(jobMapper.getJobById(1))
        with mock.patch.object(jobClient.taskService.refreshService, 'refresh_after_task'):
            self.assertTrue(owner.doJob())
            self.assertTrue(owner.runLock.acquire(timeout=15), 'job did not finalize')
            owner.runLock.release()
        with sqlite3.connect(self.db) as db:
            return db.execute('select status from job_task order by id desc limit 1').fetchone()[0]

    def assert_file(self, path, expected):
        self.assertTrue(path.is_file(), f'expected preserved file: {path.relative_to(self.root)}')
        self.assertEqual(expected, path.read_bytes())

    def test_add_only_delta_preflights_second_target_even_without_excludes(self):
        self.configure(dst='/first/:/second/')
        self.assertEqual(2, self.run_job())
        self.assertEqual(1, jobMapper.getSourceSnapshot(1)['meta']['initialized'])
        (self.source / 'addition').write_bytes(b'new')
        list_dir = LocalDriver.list

        def refuse_second(driver, path, *args, **kwargs):
            if Path(driver.root) == self.second.resolve() and path == '/':
                raise PermissionError('fixture: second root cannot be enumerated')
            return list_dir(driver, path, *args, **kwargs)

        with mock.patch.object(LocalDriver, 'list', refuse_second):
            status = self.run_job()
        self.assertFalse((self.first / 'addition').exists(), 'first target changed despite failed preflight')
        self.assert_file(self.first / 'anchor', b'nonempty')
        self.assertIn(status, (3, 6))

    def case_insensitive_first(self):
        """Resolve existing components case-insensitively, but list their stored spellings."""
        resolve = LocalDriver._resolve

        def lookup(driver, path, allow_root=True):
            target = resolve(driver, path, allow_root)
            directory = Path(driver.root)
            if directory != self.first.resolve():
                return target
            for name in target.relative_to(directory).parts:
                if directory.is_dir():
                    name = next((p.name for p in directory.iterdir() if p.name.casefold() == name.casefold()), name)
                directory /= name
            return directory

        return mock.patch.object(LocalDriver, '_resolve', lookup)

    def check_excluded_alias(self, *, method, incremental, source_path, target_path, exclude):
        self.configure(method=method, exclude=exclude)
        if incremental:
            self.assertEqual(2, self.run_job())
            self.assertEqual(1, jobMapper.getSourceSnapshot(1)['meta']['initialized'])
        source = self.source / source_path
        protected = self.first / target_path
        source.parent.mkdir(parents=True, exist_ok=True)
        protected.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b'incoming')
        protected.write_bytes(b'private original')
        with self.case_insensitive_first():
            self.run_job()
        self.assert_file(protected, b'private original')
        self.assert_file(source, b'incoming')

    def test_move_does_not_overwrite_excluded_target_leaf_spelling(self):
        self.check_excluded_alias(method=2, incremental=False, source_path='name.KEEP',
                                  target_path='name.keep', exclude='*.keep')

    def test_move_does_not_overwrite_under_excluded_target_ancestor(self):
        self.check_excluded_alias(method=2, incremental=False, source_path='docs/private/note',
                                  target_path='Docs/private/note', exclude='/Docs/private/')

    def test_incremental_move_checks_actual_target_ancestor_spelling(self):
        self.check_excluded_alias(method=2, incremental=True, source_path='docs/private',
                                  target_path='Docs/private', exclude='/Docs/private')

    def test_incremental_mirror_checks_actual_target_ancestor_spelling(self):
        self.check_excluded_alias(method=1, incremental=True, source_path='docs/private',
                                  target_path='Docs/private', exclude='/Docs/private')

    def check_changed_delete_candidate(self, *, size_changed):
        self.configure(max_size=8)
        target = self.first / 'obsolete'
        target.write_bytes(b'old')
        before = target.stat()
        updated = b'now outside size limit' if size_changed else b'new'
        list_details = taosyncClient.BuiltinClient.fileListDetailApi
        fingerprints = []

        def change_after_scan(client, path, *args, **kwargs):
            rows = list_details(client, path, *args, **kwargs)
            if path.rstrip('/') == '/first' and 'obsolete' in rows and not fingerprints:
                target.write_bytes(updated)
                # Isolate size from version: preserve mtime for the size test,
                # and force a distinct trusted local version for the equal-size test.
                mtime = before.st_mtime_ns if size_changed else before.st_mtime_ns - 10_000_000_000
                os.utime(target, ns=(before.st_atime_ns, mtime))
                fresh = client.fileInfo(path.rstrip('/') + '/obsolete')
                fingerprints.extend([rows['obsolete']['fingerprint'], fresh['fingerprint']])
            return rows

        with mock.patch.object(taosyncClient.BuiltinClient, 'fileListDetailApi', change_after_scan):
            self.run_job()
        self.assertEqual(2, len(fingerprints), 'fixture must change the file after its target scan')
        self.assertTrue(all(fingerprints))
        self.assertEqual(size_changed, fingerprints[0] == fingerprints[1])
        self.assert_file(target, updated)

    def test_target_that_grows_outside_filter_after_scan_is_not_deleted(self):
        self.check_changed_delete_candidate(size_changed=True)

    def test_target_with_new_trusted_version_but_same_size_is_not_deleted(self):
        self.check_changed_delete_candidate(size_changed=False)

    def check_failed_replacement(self, *, abort):
        self.configure()
        # One case-only rename, one directory-to-file replacement. Both
        # require protecting the existing bytes until replacement succeeds.
        source_name = 'report' if abort else 'REPORT'
        source = self.source / source_name
        source.write_bytes(b'replacement')
        old = self.first / 'report'
        if abort:
            old.mkdir()
            old = old / 'existing child'
        old.write_bytes(b'old copy')
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        download = LocalDriver.download
        cancelled = []
        def interrupt(driver, path, target, progress=None, cancel=None):
            if Path(driver.root) == self.source.resolve() and path == '/' + source_name:
                if not abort:
                    raise OSError('fixture: replacement data unavailable')
                owner.abortJob()
                cancelled.append(cancel.is_set())
                check_cancel(cancel)
                raise RuntimeError('fixture: copy not cancelled')
            return download(driver, path, target, progress, cancel)

        with mock.patch.object(LocalDriver, 'download', interrupt):
            status = self.run_job(owner)
        # A backend that refuses an unsafe conflict before transfer is also safe.
        if cancelled:
            self.assertEqual([True], cancelled)
            self.assertEqual(7, status)
        else:
            self.assertIn(status, (3, 6))
        self.assert_file(old, b'old copy')
        self.assert_file(source, b'replacement')

    def test_case_rename_failed_copy_preserves_old_target(self):
        self.check_failed_replacement(abort=False)

    def test_cancelled_directory_to_file_replacement_preserves_old_target(self):
        self.check_failed_replacement(abort=True)

    def test_quarantined_real_move_job_finishes_before_uncooperative_worker(self):
        import threading
        self.configure(method=2)
        entered, resume = threading.Event(), threading.Event()
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        upload = LocalDriver.upload
        def wait_on_driver(driver, *args, **kwargs):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError('fixture deadline')
            return upload(driver, *args, **kwargs)
        with mock.patch.object(LocalDriver, 'upload', wait_on_driver), \
                mock.patch.object(jobClient, '_BUILTIN_CANCEL_WAIT_TIMEOUT', .03), \
                mock.patch.object(jobClient.taskService.refreshService, 'refresh_after_task'):
            self.assertTrue(owner.doJob())
            try:
                self.assertTrue(entered.wait(4))
                view = owner.currentJobTask.openlistClient
                limit = view.copyLimiterForPath('/first')
                with view.tasks_lock:
                    worker, = list(view.tasks.values())
                owner.abortJob()
                self.assertTrue(owner.runLock.acquire(timeout=6))
                owner.runLock.release()
                with sqlite3.connect(self.db) as db:
                    self.assertEqual(6, db.execute('select status from job_task order by id desc limit 1').fetchone()[0])
                    self.assertEqual(7, db.execute('select status from job_task_item where fileName=?',('anchor',)).fetchone()[0])
                self.assert_file(self.source/'anchor', b'nonempty')
                self.assertEqual(1, limit.active)
                with self.assertRaisesRegex(ValueError, 'quarantined'):
                    view.mkdir('/first/blocked/')
            finally:
                resume.set()
            self.assertTrue(worker.finished.wait(4))
            self.assertEqual(0, limit.active)
            view.mkdir('/first/available/')
            self.assertTrue((self.first/'available').is_dir())
