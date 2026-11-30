"""Real mirror runs, temporary SQLite and local mounts; no external storage."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import config, sqlInit
from mapper import jobMapper
from service.engine import engineService
from service.engine.taosyncClient import BuiltinClient
from service.storage import storageService
from service.syncJob import jobClient


class MirrorCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'mirror.db'
        overrides = [(config, 'sysConfig', {'db': {'dbname': str(self.db)},
                      'server': {'password': 'test-only', 'passwdStr': 'test-only', 'source_full_scan_days': 0}})]
        overrides += [(engineService, k, {}) for k in ('clientList', 'copyLimiters', 'engineLocks', 'activeRuns')]
        for obj, name, value in overrides:
            patch = mock.patch.object(obj, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        sqlInit.init_sql()
        with sqlite3.connect(self.db) as conn:
            engine, = conn.execute('select id from list where protected=1').fetchone()
            conn.execute("insert into job(id,openlistId,srcPath,dstPath,method,sourceMode,exclude,isCron,scanIntervalS,scanIntervalT) "
                         "values(1,?,'/source/','/first/:/second/',1,1,'**/*.keep',2,0,0)", (engine,))
        for name in ('source', 'first', 'second'):
            directory = self.root / name
            directory.mkdir()
            setattr(self, name, directory)
            storageService.addMount(dict(engineId=engine, name=name, driverType='local', config={'root_path': str(directory)}))
        (self.source / 'anchor').write_bytes(b'nonempty')

    def run_job(self):
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        done = threading.Event()
        finish = owner.finishRun
        def finished(task):
            finish(task)
            done.set()
        with mock.patch.object(owner, 'finishRun', finished), mock.patch.object(jobClient.taskService.refreshService, 'refresh_after_task'):
            self.assertTrue(owner.doJob())
            self.assertTrue(done.wait(10), 'mirror did not finalize')
        with sqlite3.connect(self.db) as conn:
            return conn.execute('select status from job_task order by id desc limit 1').fetchone()[0]

    def test_full_cleanup_keeps_deeply_excluded_bytes_and_resolves_type_conflicts(self):
        for directory in (self.first, self.second):
            deep = directory / 'obsolete' / 'a' / 'b'
            deep.mkdir(parents=True)
            (deep / 'private.keep').write_bytes(b'stay')
            (deep / 'obsolete').write_bytes(b'remove')
            (directory / 'file-to-dir').write_bytes(b'old')
            (directory / 'dir-to-file').mkdir()
            (directory / 'dir-to-file' / 'old').touch()
        (self.source / 'file-to-dir').mkdir()
        (self.source / 'file-to-dir' / 'child').write_bytes(b'new')
        (self.source / 'dir-to-file').write_bytes(b'replacement')
        self.assertEqual(2, self.run_job())
        for directory in (self.first, self.second):
            self.assertEqual(b'stay', (directory / 'obsolete/a/b/private.keep').read_bytes())
            self.assertFalse((directory / 'obsolete/a/b/obsolete').exists())
            self.assertEqual(b'new', (directory / 'file-to-dir/child').read_bytes())
            self.assertEqual(b'replacement', (directory / 'dir-to-file').read_bytes())

    def test_incremental_type_change_preserves_untracked_and_retyped_target(self):
        (self.source / 'node').mkdir()
        (self.source / 'node' / 'tracked').touch()
        (self.source / 'later-directory').touch()
        self.assertEqual(2, self.run_job())
        (self.source / 'node' / 'tracked').unlink()
        (self.source / 'node').rmdir()
        (self.source / 'node').write_bytes(b'now-file')
        (self.source / 'later-directory').unlink()
        for directory in (self.first, self.second):
            (directory / 'node' / 'untracked').write_bytes(b'stay')
            (directory / 'later-directory').unlink()
            (directory / 'later-directory').mkdir()
            (directory / 'later-directory' / 'child').write_bytes(b'also-stay')
        self.assertIn(self.run_job(), (3, 6))
        for directory in (self.first, self.second):
            self.assertEqual(b'stay', (directory / 'node/untracked').read_bytes())
            # A refused replacement preserves the entire old subtree, not only the untracked entry.
            self.assertEqual(b'', (directory / 'node/tracked').read_bytes())
            self.assertEqual(b'also-stay', (directory / 'later-directory/child').read_bytes())
        self.assertTrue(next(row for row in jobMapper.getSourceSnapshot(1)['entries'] if row['path'] == 'node')['isDir'])

    def test_no_deletes_or_writes_if_later_target_cannot_be_scanned(self):
        (self.source / 'obsolete').write_bytes(b'old')
        self.assertEqual(2, self.run_job())
        (self.source / 'obsolete').unlink()
        (self.source / 'new').write_bytes(b'new')
        read = BuiltinClient.fileListDetailApi
        def fail_second(client, path, *args, **kwargs):
            if path == '/second/':
                raise OSError('fixture offline')
            return read(client, path, *args, **kwargs)
        for mode in (1, 0):
            with sqlite3.connect(self.db) as conn:
                conn.execute('update job set sourceMode=? where id=1', (mode,))
            with self.subTest(mode=mode), mock.patch.object(BuiltinClient, 'fileListDetailApi', fail_second):
                self.assertIn(self.run_job(), (3, 6))
                self.assertEqual(b'old', (self.first / 'obsolete').read_bytes())
                self.assertFalse((self.first / 'new').exists())

    def test_case_only_rename_is_applied_before_copy(self):
        (self.source / 'before').write_bytes(b'one')
        self.assertEqual(2, self.run_job())
        (self.source / 'before').rename(self.source / 'BEFORE')
        (self.source / 'BEFORE').write_bytes(b'two')
        self.assertEqual(2, self.run_job())
        for directory in (self.first, self.second):
            self.assertEqual({'BEFORE', 'anchor'}, {p.name for p in directory.iterdir()})
            self.assertEqual(b'two', (directory / 'BEFORE').read_bytes())

    def test_file_delete_never_recurses_if_target_changes_type_after_scan(self):
        (self.first / 'removed').write_bytes(b'file')
        apply = jobClient.JobTask.applyMirrorPlan
        def after_scan(task):
            (self.first / 'removed').unlink()
            (self.first / 'removed').mkdir()
            (self.first / 'removed/child').write_bytes(b'not scanned')
            apply(task)
        with mock.patch.object(jobClient.JobTask, 'applyMirrorPlan', after_scan):
            self.assertIn(self.run_job(), (3, 6))
        self.assertEqual(b'not scanned', (self.first / 'removed/child').read_bytes())

    def test_excluded_target_case_alias_cannot_be_overwritten_by_full_or_incremental_write(self):
        self.assertEqual(2, self.run_job())
        (self.source / 'name.KEEP').write_bytes(b'new')
        (self.first / 'name.keep').write_bytes(b'protected')
        for mode in (1, 0):
            with self.connect_db() as db:
                db.execute('update job set sourceMode=? where id=1', (mode,))
            with self.subTest(mode=mode):
                self.assertIn(self.run_job(), (3,6))
                self.assertEqual(b'protected', (self.first / 'name.keep').read_bytes())

    def connect_db(self):
        return sqlite3.connect(self.db)

    def test_failed_delete_pins_original_target_before_retry(self):
        victim = self.first / 'victim'
        victim.write_bytes(b'old')
        unchanged = self.first / 'delete-me'
        unchanged.write_bytes(b'unchanged')
        with mock.patch.object(BuiltinClient, 'deleteFile', side_effect=OSError('fixture deletion refused')):
            self.assertEqual(3, self.run_job())
        with self.connect_db() as db:
            old_task, = db.execute('select max(id) from job_task').fetchone()
        rows = jobMapper.getFailedJobTaskItems(old_task)
        self.assertEqual({'victim','delete-me'}, {r['fileName'] for r in rows})
        self.assertTrue(all(r['deleteFingerprint'] for r in rows))
        victim.write_bytes(b'new')  # Same size, new version.
        owner = jobClient.JobClient(jobMapper.getJobById(1))
        retry = owner.retryFiles(rows); self.assertEqual(2, retry['count'])
        self.assertTrue(owner.runLock.acquire(timeout=8)); owner.runLock.release()
        self.assertEqual(b'new',victim.read_bytes())
        self.assertFalse(unchanged.exists())
        with self.connect_db() as db:
            self.assertEqual([('delete-me',7,2),('victim',7,7)], db.execute(
                'select fileName,status,retryStatus from job_task_item where taskId=? and status=7 order by fileName',
                (old_task,)).fetchall())
