"""Regression tests for the v0.5.1 backend candidate (paging, move finalization,
password hashing, configuration precedence, notification outcomes).

Only temporary directories/SQLite databases and mocks are used; no real OpenList
instance and no data/ runtime state is touched.
"""
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import commonUtils, config, sqlInit
from common.LNG import G, set_context_lang
from mapper import userMapper
from service.notify import notifyService, sc
from service.openlist.openlistClient import LIST_PAGE_SIZE, OpenListClient
from service.syncJob import jobClient
from service.system import userService


PASSWORD_KEY = 'password'
FAKE_KEY = 'private-key&title=Ready%20Now&token=secret'


class FakeResponse:
    def __init__(self, payload, status_code=200, text=''):
        self.payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if isinstance(self.payload, ValueError):
            raise self.payload
        return self.payload


def make_client(responses):
    """Build an OpenListClient without touching the network in __init__."""
    pending = list(responses)

    def respond(url, data=None, params=None):
        if not pending:
            raise AssertionError(f'unexpected extra request: {url}')
        value = pending.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    client = object.__new__(OpenListClient)
    client.post = mock.Mock(side_effect=respond)
    return client


def page(entries, total):
    return {'content': entries, 'total': total}


DIR = {'name': 'nested', 'is_dir': True}
FILE_A = {'name': 'a.bin', 'is_dir': False, 'size': 1}
FILE_B = {'name': 'b.bin', 'is_dir': False, 'size': 2}


class DirectoryPagingTests(unittest.TestCase):
    def test_two_pages_are_merged_and_only_first_page_refreshes(self):
        responses = [page([FILE_A], 3), page([DIR, FILE_B], 3)]
        client = make_client(responses)

        details = client.fileListDetailApi('/src')

        self.assertEqual(['a.bin', 'nested/', 'b.bin'], list(details))
        self.assertTrue(details['nested/']['is_dir'])
        self.assertIsNone(details['nested/']['size'])
        self.assertEqual(2, details['b.bin']['size'])
        self.assertFalse(details['a.bin']['is_dir'])
        requests = [call.kwargs['data'] for call in client.post.call_args_list]
        self.assertEqual([1, 2], [item['page'] for item in requests])
        self.assertEqual([LIST_PAGE_SIZE, LIST_PAGE_SIZE], [item['per_page'] for item in requests])
        self.assertEqual([True, False], [item['refresh'] for item in requests])
        self.assertEqual({'/src'}, {item['path'] for item in requests})

        self.assertEqual({'a.bin': 1, 'nested/': {}, 'b.bin': 2}, make_client(responses).fileListApi('/src'))

    def test_cached_scan_never_requests_refresh(self):
        client = make_client([page([FILE_A], 1)])

        self.assertEqual({'a.bin': 1}, client.fileListApi('/src', useCache=1))

        self.assertFalse(client.post.call_args.kwargs['data']['refresh'])

    def test_file_path_list_returns_only_directories(self):
        client = make_client([page([FILE_A, DIR, FILE_B], None), page([], None)])

        self.assertEqual([{'path': 'nested'}], client.filePathList('/src'))

    def test_no_total_terminates_on_first_empty_page(self):
        client = make_client([page([FILE_A], None), page([], None)])

        self.assertEqual({'a.bin': 1}, client.fileListApi('/src'))

        self.assertEqual(2, client.post.call_count)
        self.assertEqual([True, False], [call.kwargs['data']['refresh'] for call in client.post.call_args_list])

    def test_no_total_ignores_page_number_until_empty_page(self):
        client = make_client([page([FILE_A], None), page([FILE_B], None), page([], None)])

        self.assertEqual({'a.bin': 1, 'b.bin': 2}, client.fileListApi('/src'))

        self.assertEqual([1, 2, 3], [call.kwargs['data']['page'] for call in client.post.call_args_list])

    def test_empty_directory_with_zero_total_stops_after_first_page(self):
        client = make_client([page([], 0)])
        self.assertEqual({}, client.fileListApi('/src'))
        self.assertEqual(1, client.post.call_count)

        client = make_client([page([], 0)])
        self.assertEqual({}, client.fileListDetailApi('/src'))
        self.assertEqual(1, client.post.call_count)

        client = make_client([page([], 0)])
        self.assertEqual([], client.filePathList('/src'))
        self.assertEqual(1, client.post.call_count)

    def test_empty_directory_with_null_content_is_treated_as_empty(self):
        client = make_client([{'content': None, 'total': 0}])

        self.assertEqual({}, client.fileListApi('/src'))
        self.assertEqual(1, client.post.call_count)

    def test_duplicate_name_across_pages_fails(self):
        client = make_client([page([FILE_A], 2), page([dict(FILE_A, size=99)], 2)])

        with self.assertRaisesRegex(Exception, 'duplicate name a.bin'):
            client.fileListApi('/src')

    def test_total_changed_between_pages_fails(self):
        client = make_client([page([FILE_A], 2), page([FILE_B], 5)])

        with self.assertRaisesRegex(Exception, 'total changed on page 2'):
            client.fileListApi('/src')

    def test_entries_exceeding_total_fail(self):
        client = make_client([page([FILE_A, FILE_B], 1)])

        with self.assertRaisesRegex(Exception, 'entries exceed total'):
            client.fileListDetailApi('/src')

    def test_empty_page_before_reaching_total_fails(self):
        client = make_client([page([FILE_A], 2), page([], 2)])

        with self.assertRaisesRegex(Exception, 'empty page before total'):
            client.fileListApi('/src')

    def test_invalid_total_fails(self):
        for total in ('2', True, -1, 1.5):
            with self.subTest(total=total):
                client = make_client([page([FILE_A], total)])
                with self.assertRaisesRegex(Exception, 'invalid total on page 1'):
                    client.fileListApi('/src')

    def test_invalid_payload_fails(self):
        for response in ('not-a-dict', {}, {'total': 0}, {'content': 'not-a-list'}):
            with self.subTest(response=response):
                with self.assertRaisesRegex(Exception, 'invalid page 1'):
                    make_client([response]).fileListApi('/src')

    def test_invalid_entries_fail(self):
        cases = [
            ('missing name', {'is_dir': False, 'size': 1}),
            ('empty name', {'name': '', 'is_dir': False, 'size': 1}),
            ('not a basename', {'name': 'sub/file', 'is_dir': False, 'size': 1}),
            ('parent reference', {'name': '..', 'is_dir': True}),
            ('non string name', {'name': 7, 'is_dir': False, 'size': 1}),
            ('missing size', {'name': 'a.bin', 'is_dir': False}),
            ('missing is_dir', {'name': 'a.bin', 'size': 1}),
        ]
        for label, entry in cases:
            with self.subTest(label=label):
                client = make_client([page([entry], 1)])
                with self.assertRaisesRegex(Exception, 'invalid entry'):
                    client.fileListApi('/src')

    def test_middle_page_request_error_propagates(self):
        client = make_client([page([FILE_A], 2), Exception('openlist request failed')])

        with self.assertRaisesRegex(Exception, 'openlist request failed'):
            client.fileListApi('/src')

        self.assertEqual(2, client.post.call_count)

    def test_exclusion_spec_filters_entries_with_root_relative_path(self):
        client = make_client([page([
            {'name': 'keep.mkv', 'is_dir': False, 'size': 4},
            {'name': 'skip.tmp', 'is_dir': False, 'size': 5},
            {'name': 'sub', 'is_dir': True},
        ], 3)])
        from pathspec import PathSpec
        from pathspec.patterns.gitwildmatch import GitWildMatchPattern
        spec = PathSpec.from_lines(GitWildMatchPattern, ['*.tmp'])

        details = client.fileListDetailApi('/src', spec=spec, rootPath='/src')

        self.assertEqual(['keep.mkv', 'sub/'], list(details))

    def test_exclusion_spec_with_nested_root_path(self):
        client = make_client([page([
            {'name': 'keep.mkv', 'is_dir': False, 'size': 4},
            {'name': 'skip.tmp', 'is_dir': False, 'size': 5},
        ], 2)])
        from pathspec import PathSpec
        from pathspec.patterns.gitwildmatch import GitWildMatchPattern
        spec = PathSpec.from_lines(GitWildMatchPattern, ['/nested/*.tmp'])

        details = client.fileListDetailApi('/src/nested', spec=spec, rootPath='/src')

        self.assertEqual(['keep.mkv'], list(details))


def build_move_task(job=None):
    """Build a JobTask with the state that finalizeMoves()/sync() rely on."""
    task = object.__new__(jobClient.JobTask)
    task.taskId = 42
    task.job = job if job is not None else {
        'srcPath': '/src',
        'dstPath': '/dst',
        'method': 2,
        'scanIntervalS': 0,
        'scanIntervalT': 0,
        'useCacheS': 0,
        'useCacheT': 0,
        'exclude': None,
        'id': 42,
        'sourceMode': 0,
    }
    task.openlistClient = mock.Mock()
    task.moveGroups = {}
    task.moveLock = threading.RLock()
    task.moveScanMetadata = {}
    task.finish = []
    task.pendingTargetDeletes = []
    task.doing = {}
    task.breakFlag = False
    task.scanFailed = False
    task.sourceScanAttempted = False
    task.sourceScanFailed = False
    task.sourceSnapshot = {}
    task.targetScanMetadata = {}
    task.sourceSnapshotIdentity = None
    task.fullCompare = True
    task.movedSourcePaths = set()
    task.previousSourceSnapshot = None
    task.scanFinish = False
    return task


def register_move_target(task, src_path, dst_path, file_name, size, metadata, status=2):
    """Register one move target the way listDir()+recordMoveCopy() would."""
    task.moveScanMetadata[task._moveGroupKey(src_path, file_name)] = metadata
    key, is_new = task._registerMoveTarget(src_path, dst_path, file_name, size)
    if is_new:
        task.recordMoveCopy(key, dst_path, status, None if status == 2 else 'copy task failed',
                            src_path, file_name, size, 'openlist-task', 1)
    return key


class MoveFinalizationTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')

    def bind_identity(self, task):
        task.job.setdefault('id', task.taskId)
        task.sourceSnapshotIdentity = jobClient.jobMapper.sourceSnapshotIdentity(task.job, None)
        for obj, key, value in ((jobClient.configService, 'getGlobalExclude', None),
                                (jobClient.jobMapper, 'getJobById', task.job)):
            patch = mock.patch.object(obj, key, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
    def success_task(self, file_name='f.mkv', size=10, digest='A' * 64):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1:/dst2', 'method': 2,
                                'scanIntervalS': 0})
        self.bind_identity(task)
        metadata = {'is_dir': False, 'size': size, 'sha256': digest}
        register_move_target(task, '/src/sub/', '/dst1/sub/', file_name, size, metadata)
        register_move_target(task, '/src/sub/', '/dst2/sub/', file_name, size, metadata)
        task.openlistClient.deleteFile = mock.Mock()
        return task

    def test_expected_targets_map_nested_relative_paths_for_every_destination(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dstA:/dstB/', 'method': 2})
        group = {'srcPath': '/src/sub/deep/', 'fileName': 'f.mkv'}

        self.assertEqual({'/dstA/sub/deep/', '/dstB/sub/deep/'}, task._expectedMoveTargets(group))

    def test_expected_targets_normalize_root_and_empty_destinations(self):
        task = build_move_task({'srcPath': '/src/', 'dstPath': '/dstA::  ', 'method': 2})
        group = {'srcPath': '/src/', 'fileName': 'f.mkv'}

        self.assertEqual({'/dstA/'}, task._expectedMoveTargets(group))

    def test_expected_targets_reject_source_outside_configured_root(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dstA', 'method': 2})
        group = {'srcPath': '/elsewhere/', 'fileName': 'f.mkv'}

        self.assertEqual(set(), task._expectedMoveTargets(group))

    def test_success_verifies_targets_and_deletes_source_once(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(side_effect=lambda path: {
            'is_dir': False, 'size': 10, 'sha256': 'a' * 64})

        task.finalizeMoves()

        task.openlistClient.deleteFile.assert_called_once_with('/src/sub/', ['f.mkv'], 0)
        verified = [call.args[0] for call in task.openlistClient.fileInfo.call_args_list]
        self.assertEqual(['/dst1/sub/f.mkv', '/dst2/sub/f.mkv', '/src/sub/f.mkv'], verified)
        self.assertEqual(['/dst1/sub/', '/dst2/sub/'], [item['dstPath'] for item in task.finish])
        self.assertEqual([2, 2], [item['status'] for item in task.finish])
        self.assertTrue(all(item['errMsg'] is None for item in task.finish))
        self.assertTrue(task.moveGroups[next(iter(task.moveGroups))]['finalized'])

    def test_success_is_recorded_once_when_finalized_twice(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(side_effect=lambda path: {
            'is_dir': False, 'size': 10, 'sha256': 'a' * 64})

        task.finalizeMoves()
        task.finalizeMoves()

        self.assertEqual(2, len(task.finish))
        task.openlistClient.deleteFile.assert_called_once()

    def test_existing_same_size_target_is_counted_as_successful_move_target(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1', 'method': 2,
                                'scanIntervalS': 0, 'scanIntervalT': 0,
                                'useCacheS': 0, 'useCacheT': 0})
        self.bind_identity(task)
        task.openlistClient.fileListDetailApi = mock.Mock(return_value={
            'f.mkv': {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}})
        task.openlistClient.fileListApi = mock.Mock(return_value={'f.mkv': 10})
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 10, 'sha256': 'a' * 64})
        task.openlistClient.deleteFile = mock.Mock()

        task.syncWithHave('/src/', '/dst1/', None, '/src/', '/dst1/', True)
        task.finalizeMoves()

        group = task.moveGroups[('/src/', 'f.mkv')]
        self.assertEqual({'/dst1/': {'status': 2, 'errMsg': None}}, group['targets'])
        self.assertEqual(['/dst1/'], [item['dstPath'] for item in task.finish])
        self.assertEqual([2], [item['status'] for item in task.finish])
        task.openlistClient.deleteFile.assert_called_once_with('/src/', ['f.mkv'], 0)

    def assert_source_retained(self, task, reason):
        task.finalizeMoves()
        task.openlistClient.deleteFile.assert_not_called()
        expect_per_target = len(task._expectedMoveTargets(next(iter(task.moveGroups.values()))))
        self.assertEqual(expect_per_target, len(task.finish))
        for item in task.finish:
            self.assertEqual(7, item['status'])
            self.assertIn(reason, item['errMsg'])
            self.assertTrue(item['errMsg'].startswith('Source retained: '))

    def test_failed_target_copy_retains_source_and_records_each_target(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1:/dst2', 'method': 2,
                                'scanIntervalS': 0})
        metadata = {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/dst1/', 'f.mkv', 10, metadata, status=2)
        register_move_target(task, '/src/', '/dst2/', 'f.mkv', 10, metadata, status=7)
        task.openlistClient.deleteFile = mock.Mock()
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 10, 'sha256': 'a' * 64})

        self.assert_source_retained(task, 'one or more target copy tasks failed')

        self.assertEqual(['/dst1/', '/dst2/'], [item['dstPath'] for item in task.finish])
        task.openlistClient.fileInfo.assert_not_called()

    def test_unregistered_destination_retains_source(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1:/dst2', 'method': 2,
                                'scanIntervalS': 0})
        metadata = {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/dst1/', 'f.mkv', 10, metadata)
        task.openlistClient.deleteFile = mock.Mock()

        self.assert_source_retained(task, 'target set incomplete')

        self.assertEqual(['/dst1/', '/dst2/'], [item['dstPath'] for item in task.finish])

    def test_target_verification_failure_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(
            side_effect=Exception('openlist request timed out'))

        self.assert_source_retained(task, 'target verification request failed')

    def test_missing_target_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(
            side_effect=Exception('openlist fail, code: 404 not found'))

        self.assert_source_retained(task, 'target missing (fs/get returned not found)')

    def test_target_size_mismatch_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 11, 'sha256': 'a' * 64})

        self.assert_source_retained(task, 'target size mismatch')

    def test_target_hash_mismatch_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 10, 'sha256': 'b' * 64})

        self.assert_source_retained(task, 'target hash mismatch')

    def test_target_without_comparable_hash_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 10})

        self.assert_source_retained(task, 'no comparable content hash')

    def test_missing_source_baseline_retains_source(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst1:/dst2', 'method': 2,
                                'scanIntervalS': 0})
        for dst_path in ('/dst1/', '/dst2/'):
            task.moveScanMetadata[task._moveGroupKey('/src/', 'f.mkv')] = {'is_dir': False, 'size': 10}
            task._registerMoveTarget('/src/', dst_path, 'f.mkv', 10)
        task.openlistClient.deleteFile = mock.Mock()
        task.openlistClient.fileInfo = mock.Mock(return_value={
            'is_dir': False, 'size': 10, 'sha256': 'a' * 64})

        self.assert_source_retained(task, 'no reliable version baseline')

        task.openlistClient.fileInfo.assert_not_called()

    def test_changed_source_size_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(side_effect=lambda path: {
            'is_dir': False, 'size': 99 if path.startswith('/src') else 10, 'sha256': 'a' * 64})

        self.assert_source_retained(task, 'source has changed: size differs')

    def test_changed_source_version_retains_source(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(side_effect=lambda path: {
            'is_dir': False, 'size': 10, 'sha256': ('b' if path.startswith('/src') else 'a') * 64})

        self.assert_source_retained(task, 'source has changed: version marker differs')

    def test_source_without_version_marker_is_retained(self):
        task = self.success_task()
        task.openlistClient.fileInfo = mock.Mock(side_effect=lambda path: (
            {'is_dir': False, 'size': 10} if path.startswith('/src') else
            {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}))

        self.assert_source_retained(task, 'source version marker missing')

    def test_source_verification_error_retains_source(self):
        task = self.success_task()

        def info(path):
            if path.startswith('/dst'):
                return {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
            raise Exception('openlist connection reset')

        task.openlistClient.fileInfo = mock.Mock(side_effect=info)

        self.assert_source_retained(task, 'source verification request failed')

    def test_deleted_source_before_verification_retains_source(self):
        task = self.success_task()

        def info(path):
            if path.startswith('/dst'):
                return {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
            raise Exception('openlist fail, code: 404 not found')

        task.openlistClient.fileInfo = mock.Mock(side_effect=info)

        self.assert_source_retained(task, 'source has changed or was removed')

    def test_scan_failure_retains_source_without_verification(self):
        task = self.success_task()
        task.scanFailed = True
        task.openlistClient.fileInfo = mock.Mock()

        self.assert_source_retained(task, 'directory scan failed')

        task.openlistClient.fileInfo.assert_not_called()

    def test_break_flag_retains_source(self):
        task = self.success_task()
        task.breakFlag = True
        task.openlistClient.fileInfo = mock.Mock()

        self.assert_source_retained(task, 'job aborted before move verification')

        task.openlistClient.fileInfo.assert_not_called()

    def test_move_mode_is_ignored_for_non_move_jobs(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst', 'method': 1,
                                'scanIntervalS': 0})
        task.openlistClient.deleteFile = mock.Mock()

        task.finalizeMoves()

        task.openlistClient.deleteFile.assert_not_called()
        self.assertEqual([], task.finish)

    def test_overlapping_source_and_target_roots_are_rejected(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/src', 'method': 2,
                                'scanIntervalS': 0, 'scanIntervalT': 0,
                                'useCacheS': 0, 'useCacheT': 0})
        metadata = {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/src/', 'f.mkv', 10, metadata)
        task.openlistClient.deleteFile = mock.Mock()

        self.assert_source_retained(task, 'overlap')

    def test_overlapping_destination_roots_are_rejected(self):
        task = build_move_task({'srcPath': '/src', 'dstPath': '/dst:/dst/nested', 'method': 2,
                                'scanIntervalS': 0, 'scanIntervalT': 0,
                                'useCacheS': 0, 'useCacheT': 0})
        metadata = {'is_dir': False, 'size': 10, 'sha256': 'a' * 64}
        register_move_target(task, '/src/', '/dst/', 'f.mkv', 10, metadata)
        register_move_target(task, '/src/', '/dst/nested/', 'f.mkv', 10, metadata)
        task.openlistClient.deleteFile = mock.Mock()

        self.assert_source_retained(task, 'overlap')


class FullSyncDeletionTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        self.task = build_move_task({'id': 42, 'srcPath': '/src', 'dstPath': '/dst1/:/dst2/',
                                     'method': 1, 'sourceMode': 0, 'exclude': None,
                                     'scanIntervalS': 0, 'scanIntervalT': 0,
                                     'useCacheS': 0, 'useCacheT': 0})
        self.task.copyFile = mock.Mock()
        self.task.delFile = mock.Mock()
        self.task.copyHook = mock.Mock()
        self.snapshotReplace = mock.Mock()
        self.snapshotGet = mock.Mock(return_value={
            'meta': {'jobId': 42, 'initialized': 0, 'scanTime': None, 'entryCount': 0,
                     'fullScanTime': None, 'identity': None},
            'entries': [],
        })

    def run_sync(self, listings):
        normalized = {path.rstrip('/') + '/': value for path, value in listings.items()}

        def list_dir(path, *args, **kwargs):
            value = normalized[path.rstrip('/') + '/']
            if isinstance(value, Exception):
                raise value
            if path.rstrip('/') == '/src':
                self.task.sourceScanAttempted = True
                self.task.recordSourceEntries(path, '/src/', value)
            else:
                self.task.targetScanMetadata.update({(self.task._normalizedVirtualRoot(path), name): {}
                                                     for name in value})
            return value

        self.task.listDir = mock.Mock(side_effect=list_dir)
        with mock.patch.object(jobClient.configService, 'getGlobalExclude', return_value=None), \
                mock.patch.object(jobClient.jobMapper, 'getSourceSnapshot', self.snapshotGet), \
                mock.patch.object(jobClient.jobMapper, 'replaceSourceSnapshot', self.snapshotReplace):
            self.task.sync()
            self.task.finishMirrorDeletes()
            self.task.commitSourceSnapshot()
        return self.task

    def test_complete_scan_flushes_deletion_queue_last(self):
        events = []
        self.task.copyFile = mock.Mock(side_effect=lambda path, dst, name, size: events.append(('copy', name)))
        self.task.delFile = mock.Mock(side_effect=lambda path, name, size: events.append(('del', name)))
        self.run_sync({'/src/': {'a.bin': 1}, '/dst1/': {'b.bin': 2}, '/dst2/': {'c.bin': 3}})

        self.assertTrue(self.task.scanFinish)
        self.assertFalse(self.task.scanFailed)
        self.assertEqual([('copy', 'a.bin'), ('copy', 'a.bin'), ('del', 'b.bin'), ('del', 'c.bin')], events)
        self.assertEqual([mock.call('/dst1/', 'b.bin', 2), mock.call('/dst2/', 'c.bin', 3)],
                         self.task.delFile.call_args_list)

    def test_scan_exception_keeps_target_and_never_flushes_queue(self):
        self.task.pendingTargetDeletes = [('/dst1/', 'stale.bin', 5)]

        self.run_sync({'/src/': Exception('openlist scan failed'), '/dst1/': {}, '/dst2/': {}})

        self.assertTrue(self.task.scanFailed)
        self.assertTrue(self.task.scanFinish)
        self.task.delFile.assert_not_called()
        self.assertEqual([('/dst1/', 'stale.bin', 5)], self.task.pendingTargetDeletes)

    def test_empty_source_root_keeps_target(self):
        self.run_sync({'/src/': {}, '/dst1/': {'keep.bin': 3}, '/dst2/': {}})

        self.assertTrue(self.task.scanFailed)
        self.task.delFile.assert_not_called()
        status = self.task.copyHook.call_args.kwargs
        self.assertEqual(7, status['status'])
        self.assertIn('source root is empty', status['errMsg'])

    def test_failed_target_scan_does_not_queue_deletions(self):
        self.run_sync({'/src/': {'a.bin': 1}, '/dst1/': Exception('openlist target scan failed'),
                       '/dst2/': {}})

        self.assertTrue(self.task.scanFailed)
        self.task.delFile.assert_not_called()
        self.assertEqual([], self.task.pendingTargetDeletes)


class PasswordHashTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        userService.ERR_PWD.clear()
        userMapper.users.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / 'users.db'
        with sqlite3.connect(self.db_path) as conn:
            conn.execute('create table user_list(id integer primary key, userName text, passwd text)')
        self.previous_config = config.sysConfig
        config.sysConfig = {
            'db': {'dbname': str(self.db_path)},
            'server': {'passwdStr': FAKE_KEY, PASSWORD_KEY: 'unused'},
        }

    def tearDown(self):
        config.sysConfig = self.previous_config
        userMapper.users.clear()
        userService.ERR_PWD.clear()
        self.temp_dir.cleanup()

    def insert_user(self, passwd):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("insert into user_list(id, userName, passwd) values (1, 'admin', ?)", (passwd,))
        userMapper.users.clear()

    def stored_passwd(self):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute('select passwd from user_list where id=1').fetchone()[0]

    def test_new_hashes_use_distinct_salts_and_verify(self):
        first = commonUtils.hashPasswd('correct horse')
        second = commonUtils.hashPasswd('correct horse')

        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith(commonUtils.PASSWD_SCHEME + '$'))
        self.assertNotEqual(first.split('$')[2], second.split('$')[2])
        self.assertTrue(commonUtils.verifyPasswd('correct horse', first))
        self.assertTrue(commonUtils.verifyPasswd('correct horse', second))
        self.assertFalse(commonUtils.verifyPasswd('wrong horse', first))

    def test_legacy_md5_digest_still_verifies(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        self.assertRegex(legacy, r'^[0-9a-f]{32}$')

        self.assertTrue(commonUtils.verifyPasswd('old-pass', legacy))
        self.assertFalse(commonUtils.verifyPasswd('other-pass', legacy))

    def test_invalid_stored_formats_are_rejected_without_raising(self):
        scheme = commonUtils.PASSWD_SCHEME
        invalid = [
            None, '', 'not-a-hash',
            f'{scheme}$',
            f'{scheme}$abc$' + 'a' * 32 + '$' + '0' * 64,
            f'{scheme}$0$' + 'a' * 32 + '$' + '0' * 64,
            f'{scheme}$-5$' + 'a' * 32 + '$' + '0' * 64,
            f'{scheme}$120000$' + 'a' * 31 + '$' + '0' * 64,
            f'{scheme}$120000$' + 'a' * 32 + '$' + '0' * 63,
            f'{scheme}$120000$' + 'zz' * 16 + '$' + '0' * 64,
            f'{scheme}$120000$' + 'a' * 32 + '$' + 'zz' * 32,
            f'{scheme}$120000$' + 'a' * 32,
        ]
        for stored in invalid:
            with self.subTest(stored=stored):
                self.assertFalse(commonUtils.verifyPasswd('anything', stored))

    def test_iteration_count_upper_bound_is_enforced(self):
        """A corrupted stored hash must not be able to force arbitrary PBKDF2 work."""
        stored = f'{commonUtils.PASSWD_SCHEME}$1000000000$' + 'a' * 32 + '$' + '0' * 64
        with mock.patch.object(commonUtils.hashlib, 'pbkdf2_hmac',
                               return_value=b'\xff' * 32) as pbkdf2_mock:
            self.assertFalse(commonUtils.verifyPasswd('anything', stored))

        self.assertFalse(pbkdf2_mock.called, 'iteration count is not bounded before hashing')
        self.assertFalse(commonUtils.verifyPasswd('anything', ''))

    def test_login_upgrades_legacy_digest_atomically(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        self.insert_user(legacy)

        user = userService.checkPwd(1, 'old-pass')

        upgraded = self.stored_passwd()
        self.assertNotEqual(legacy, upgraded)
        self.assertTrue(upgraded.startswith(commonUtils.PASSWD_SCHEME + '$'))
        self.assertTrue(commonUtils.verifyPasswd('old-pass', upgraded))
        self.assertEqual(upgraded, user['passwd'])

    def test_login_rejects_wrong_password_and_keeps_stored_digest(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        self.insert_user(legacy)

        with self.assertRaisesRegex(Exception, G('passwd_wrong')):
            userService.checkPwd(1, 'wrong-pass')

        self.assertEqual(legacy, self.stored_passwd())

    def test_concurrent_reset_wins_over_rehash(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        concurrent = commonUtils.hashPasswd('reset-by-concurrent-request')
        self.insert_user(concurrent)

        user = userMapper.updatePasswdIfCurrent(1, legacy, commonUtils.hashPasswd('old-pass'))

        self.assertEqual(concurrent, self.stored_passwd())
        self.assertEqual(concurrent, user['passwd'])

    def test_update_passwd_if_current_applies_matching_digest(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        self.insert_user(legacy)
        replacement = commonUtils.hashPasswd('old-pass')

        user = userMapper.updatePasswdIfCurrent(1, legacy, replacement)

        self.assertEqual(replacement, self.stored_passwd())
        self.assertEqual(replacement, user['passwd'])

    def test_edit_password_stores_new_algorithm(self):
        legacy = commonUtils.legacyPasswdHash('old-pass')
        self.insert_user(legacy)

        userService.editPasswd(1, 'new-pass', 'old-pass')

        stored = self.stored_passwd()
        self.assertTrue(commonUtils.verifyPasswd('new-pass', stored))
        self.assertFalse(commonUtils.verifyPasswd('old-pass', stored))
        self.assertEqual(stored, userMapper.getUserById(1)['passwd'])

    def test_reset_password_stores_new_algorithm(self):
        self.insert_user(commonUtils.hashPasswd('old-pass'))

        userService.resetPasswd('admin', FAKE_KEY, 'reset-pass')

        stored = self.stored_passwd()
        self.assertTrue(commonUtils.verifyPasswd('reset-pass', stored))
        self.assertFalse(commonUtils.verifyPasswd('old-pass', stored))

    def test_generated_reset_password_stores_new_algorithm(self):
        self.insert_user(commonUtils.hashPasswd('old-pass'))

        generated = userService.resetPasswd('admin', FAKE_KEY)

        self.assertEqual(8, len(generated))
        self.assertTrue(commonUtils.verifyPasswd(generated, self.stored_passwd()))

    def test_reset_password_still_requires_configured_key(self):
        self.insert_user(commonUtils.hashPasswd('old-pass'))

        with self.assertRaisesRegex(Exception, G('key_wrong')):
            userService.resetPasswd('admin', 'wrong-key', 'reset-pass')

        self.assertTrue(commonUtils.verifyPasswd('old-pass', self.stored_passwd()))

    def test_fresh_database_stores_pbkdf2_hash(self):
        fresh_db = Path(self.temp_dir.name) / 'fresh.db'
        config.sysConfig = {
            'db': {'dbname': str(fresh_db)},
            'server': {'passwdStr': FAKE_KEY, PASSWORD_KEY: 'configured-pass'},
        }

        sqlInit.init_sql()

        with sqlite3.connect(fresh_db) as conn:
            stored = conn.execute("select passwd from user_list where userName='admin'").fetchone()[0]
        self.assertTrue(stored.startswith(commonUtils.PASSWD_SCHEME + '$'))
        self.assertNotEqual(hashlib.md5(b'configured-pass' + FAKE_KEY.encode()).hexdigest(), stored)
        self.assertTrue(commonUtils.verifyPasswd('configured-pass', stored))
        self.assertFalse(commonUtils.verifyPasswd('configured-pass-wrong', stored))


class ConfigPrecedenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_cwd = os.getcwd()
        self.previous_config = config.sysConfig
        os.chdir(self.temp_dir.name)
        Path('data').mkdir()
        config.sysConfig = None

    def tearDown(self):
        config.sysConfig = self.previous_config
        os.chdir(self.previous_cwd)
        self.temp_dir.cleanup()

    def read_config(self, env=None, ini=None):
        if ini is not None:
            Path('data/config.ini').write_text(ini, encoding='utf-8')
        config.sysConfig = None
        with mock.patch.dict(os.environ, env or {}, clear=True):
            result = config.getConfig()
            self.environ_after = dict(os.environ)
        return result

    def test_defaults_apply_without_environment_or_config_file(self):
        server = self.read_config()['server']

        self.assertEqual(8023, server['port'])
        self.assertEqual(2, server['expires'])
        self.assertEqual(72, server['timeout'])
        self.assertEqual(config.DEFAULT_PASSWORD, server[PASSWORD_KEY])
        self.assertTrue(Path('data/secret.key').exists())

    def test_environment_overrides_defaults(self):
        server = self.read_config({'OPENLISTSYNC_PORT': '9100', 'OPENLISTSYNC_EXPIRES': '5',
                                   'OPENLISTSYNC_TASK_TIMEOUT': '36',
                                   'OPENLISTSYNC_TIMEOUT': '99',
                                   'OPENLISTSYNC_PASSWORD': 'env-pass'})['server']

        self.assertEqual(9100, server['port'])
        self.assertEqual(5, server['expires'])
        self.assertEqual(36, server['timeout'])
        self.assertEqual('env-pass', server[PASSWORD_KEY])

    def test_timeout_environment_alias_is_used_when_primary_missing(self):
        server = self.read_config({'OPENLISTSYNC_TIMEOUT': '48'})['server']

        self.assertEqual(48, server['timeout'])

    def test_config_file_overrides_environment_for_valid_items(self):
        ini = (f'[OpenlistSync]\nport=9200\nexpires=7\ntask_timeout=12\n'
               f'{PASSWORD_KEY.lower()}=file-pass\ncustomFlag=abc\n')
        server = self.read_config({'OPENLISTSYNC_PORT': '9100', 'OPENLISTSYNC_PASSWORD': 'env-pass'},
                                  ini)['server']

        self.assertEqual(9200, server['port'])
        self.assertEqual(7, server['expires'])
        self.assertEqual(12, server['timeout'])
        self.assertEqual('file-pass', server[PASSWORD_KEY])
        self.assertEqual('abc', self.environ_after.get('customFlag'))

    def test_environment_password_is_kept_when_config_file_omits_it(self):
        server = self.read_config({'OPENLISTSYNC_PASSWORD': 'env-pass'},
                                  '[OpenlistSync]\nport=9200\n')['server']

        self.assertEqual(9200, server['port'])
        self.assertEqual('env-pass', server[PASSWORD_KEY])

    def test_invalid_environment_item_does_not_block_other_items(self):
        with self.assertLogs(level='WARNING') as logs:
            server = self.read_config({'OPENLISTSYNC_PORT': 'not-a-number',
                                       'OPENLISTSYNC_EXPIRES': '5'})['server']

        self.assertEqual(8023, server['port'])
        self.assertEqual(5, server['expires'])
        self.assertTrue(any('OPENLISTSYNC_PORT' in line for line in logs.output))

    def test_invalid_config_item_keeps_valid_environment_value(self):
        with self.assertLogs(level='WARNING'):
            server = self.read_config({'OPENLISTSYNC_PORT': '9100'},
                                      '[OpenlistSync]\nport=not-a-number\nexpires=8\n')['server']

        self.assertEqual(9100, server['port'])
        self.assertEqual(8, server['expires'])

    def test_blank_config_password_keeps_environment_value(self):
        server = self.read_config({'OPENLISTSYNC_PASSWORD': 'env-pass'},
                                  f'[OpenlistSync]\n{PASSWORD_KEY.lower()}=\n')['server']

        self.assertEqual('env-pass', server[PASSWORD_KEY])

    def test_broken_config_file_falls_back_to_environment(self):
        with self.assertLogs(level='ERROR'):
            server = self.read_config({'OPENLISTSYNC_PORT': '9100'},
                                      '[OpenlistSync\nport=9200\n')['server']

        self.assertEqual(9100, server['port'])


class NotificationOutcomeTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')

    def custom_notify(self, method='POST', content_type='application/json'):
        return {'method': 0, 'params': json.dumps({
            'url': 'https://hook.test/endpoint', 'method': method,
            'contentType': content_type, 'needContent': True,
            'titleName': 'title', 'contentName': 'content'})}

    def test_custom_webhook_accepts_all_2xx_statuses(self):
        for status in (200, 201, 202, 204):
            with self.subTest(status=status):
                notify = self.custom_notify()
                with mock.patch.object(notifyService.requests, 'request',
                                       return_value=FakeResponse({'ok': True}, status)):
                    notifyService.sendNotify(notify, 'Title', 'Content')

    def test_custom_webhook_rejects_non_2xx_statuses(self):
        for status in (199, 302, 400, 500):
            with self.subTest(status=status):
                notify = self.custom_notify()
                with mock.patch.object(notifyService.requests, 'request',
                                       return_value=FakeResponse({'ok': True}, status)):
                    with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                        notifyService.sendNotify(notify, 'Title', 'Content')

    def test_serverchan_code_zero_succeeds(self):
        notify = {'method': 1, 'params': json.dumps({'sendKey': 'SCT123token'})}
        with mock.patch.object(sc.requests, 'post',
                               return_value=FakeResponse({'code': 0})) as post_mock:
            notifyService.sendNotify(notify, 'Title', 'Content')
        self.assertTrue(post_mock.call_args.args[0].startswith('https://sctapi.ftqq.com/'))

    def test_serverchan_application_error_fails(self):
        # Current behavior collapses the ServerChan error detail into a generic message.
        notify = {'method': 1, 'params': json.dumps({'sendKey': 'SCT123token'})}
        with mock.patch.object(sc.requests, 'post',
                               return_value=FakeResponse({'code': 40001, 'error': 'bad sendkey'})):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_serverchan_non_2xx_fails(self):
        notify = {'method': 1, 'params': json.dumps({'sendKey': 'SCT123token'})}
        with mock.patch.object(sc.requests, 'post',
                               return_value=FakeResponse({}, 502, text='bad gateway')):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_dingtalk_application_error_fails(self):
        notify = {'method': 2, 'params': json.dumps({'url': 'https://oapi.dingtalk.test/robot'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'errcode': 0, 'errmsg': 'ok'})):
            notifyService.sendNotify(notify, 'Title', 'Content')

        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'errcode': 310000, 'errmsg': 'sign not match'})):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_dingtalk_non_2xx_fails(self):
        notify = {'method': 2, 'params': json.dumps({'url': 'https://oapi.dingtalk.test/robot'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'errcode': 0}, 500)):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_dingtalk_accepts_created_status(self):
        notify = {'method': 2, 'params': json.dumps({'url': 'https://oapi.dingtalk.test/robot'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'errcode': 0}, 201)):
            notifyService.sendNotify(notify, 'Title', 'Content')

    def wecom_notify(self):
        return {'method': 3, 'params': json.dumps({
            'corpid': 'corp-id', 'agentid': '1000002', 'corpsecret': 'private-secret'})}

    def test_wecom_token_error_fails_before_sending(self):
        with mock.patch.object(notifyService.requests, 'get',
                               return_value=FakeResponse({'errcode': 40013, 'errmsg': 'invalid corpid'})), \
                mock.patch.object(notifyService.requests, 'post') as post_mock:
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(self.wecom_notify(), 'Title', 'Content')

        post_mock.assert_not_called()

    def test_wecom_message_error_fails(self):
        with mock.patch.object(notifyService.requests, 'get',
                               return_value=FakeResponse({'errcode': 0, 'access_token': 'token'})), \
                mock.patch.object(notifyService.requests, 'post',
                                  return_value=FakeResponse({'errcode': 40058, 'errmsg': 'invalid agentid'})):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(self.wecom_notify(), 'Title', 'Content')

    def test_wecom_token_without_access_token_fails(self):
        with mock.patch.object(notifyService.requests, 'get',
                               return_value=FakeResponse({'errcode': 0})), \
                mock.patch.object(notifyService.requests, 'post') as post_mock:
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(self.wecom_notify(), 'Title', 'Content')
        post_mock.assert_not_called()

    def test_lark_application_error_fails(self):
        notify = {'method': 4, 'params': json.dumps({'url': 'https://open.larksuite.test/hook/token'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'code': 0})):
            notifyService.sendNotify(notify, 'Title', 'Content')

        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'code': 19001, 'msg': 'param invalid'})):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_not_modified_status_is_rejected(self):
        notify = {'method': 4, 'params': json.dumps({'url': 'https://open.larksuite.test/hook/token'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse({'code': 0}, 304)):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')

    def test_non_object_json_response_is_rejected(self):
        notify = {'method': 4, 'params': json.dumps({'url': 'https://open.larksuite.test/hook/token'})}
        with mock.patch.object(notifyService.requests, 'post',
                               return_value=FakeResponse([1, 2, 3])):
            with self.assertRaisesRegex(Exception, G('notify_response_invalid')):
                notifyService.sendNotify(notify, 'Title', 'Content')


if __name__ == '__main__':
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
