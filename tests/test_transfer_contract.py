"""File status, metadata and accounting independent of remote storage accounts."""
import unittest
from types import SimpleNamespace
from unittest import mock

from pathspec import PathSpec
from common.fileFingerprint import contentHashes
from common.LNG import set_context_lang
from service.openlist.openlistClient import OpenListClient
from service.syncJob import jobClient


class TransferContractTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        self.client = mock.Mock(spec=OpenListClient)
        self.task = SimpleNamespace(taskId=1, breakFlag=False, scanFailed=False, lastWatching=0,
                                    job={'srcPath': '/s/', 'scanIntervalT': 0}, openlistClient=self.client,
                                    sourceSnapshot={'f': {'contentHashes': {'sha1': 'a' * 40}}})
        self.item = jobClient.CopyItem('/s/', '/d/', 'f', 9, 0, self.task)
        self.item.openlistTaskId = 'fixture-copy'

    def watch(self):
        with mock.patch.object(jobClient.time, 'sleep'):
            self.item.checkAndGetStatus()

    def test_status_recovers_after_transient_failure_without_resubmitting(self):
        self.client.taskInfo.side_effect = [OSError('temporarily unavailable'), {'state': 2, 'progress': 100}]
        self.watch()
        self.assertEqual((2, 100), (self.item.status, self.item.progress))
        self.assertEqual(2, self.client.taskInfo.call_count)
        self.client.copyFile.assert_not_called()

    def test_unconfirmed_cancel_does_not_forget_a_still_running_remote_task(self):
        self.task.breakFlag = True
        self.client.taskInfo.return_value = {'state': 1, 'progress': 50}
        self.watch()
        self.assertEqual(7, self.item.status)
        self.assertIn('confirm', self.item.errMsg)
        self.client.copyTaskDelete.assert_not_called()

    def test_terminal_failure_reconciles_only_proven_new_delivery(self):
        self.client.taskInfo.return_value = {'state': 7, 'error': 'fixture finalization error'}
        for baseline, digest, expected in [(False, 'a', 7), (True, 'b', 7), (True, 'a', 2)]:
            with self.subTest(baseline=baseline, digest=digest):
                self.item.canVerifyDelivery = baseline
                self.client.fileListDetailApi.return_value = {'f': {'is_dir': False, 'size': 9, 'sha1': digest * 40}}
                self.watch()
                self.assertEqual(expected, self.item.status)
                self.assertIn('fixture finalization error', self.item.errMsg)

    def test_live_speed_includes_overlapping_scan_but_excludes_rapid_and_deleted_bytes(self):
        t = object.__new__(jobClient.JobTask)
        t.waiting, t.doing, t.isRetry, t.scanFinish = [], {}, False, True
        t.createTime, t.firstSync, t.scanFinishedAt = 10., 15.25, 20.
        t.finish = [dict(status=2, fileSize=size, type=op, rapidUpload=rapid, createTime=18, isPath=0)
                    for size, op, rapid in [(3, 0, 0), (5, 2, 1), (8, 1, 0)]]
        with mock.patch.object(jobClient.time, 'time', return_value=25.75):
            current = t.getCurrent()
        self.assertEqual((10.5, 5, 8), (current['transferDuration'], current['rapidUploadSize'], current['size']['success']))

    def test_opaque_and_malformed_hashes_are_not_content_evidence(self):
        self.assertEqual({}, contentHashes({'fingerprint': 'inode:sha256:' + 'a' * 64, 'sha1': 'x' * 40, 'md5': 'aaa'}))
        with self.assertRaises(ValueError):
            contentHashes({'sha1': 'a' * 40, 'contentHashes': {'SHA-1': 'b' * 40}})

    def test_external_filters_use_normalized_root_relative_path(self):
        c = object.__new__(OpenListClient)
        c._directoryEntries = mock.Mock(return_value=[{'name': 'protected', 'is_dir': False, 'size': 3}])
        self.assertEqual({}, c.fileListDetailApi('/mount/old/nested/', spec=PathSpec.from_lines('gitwildmatch', ['/old/nested/protected']), rootPath='/mount/'))

    def test_external_file_removal_refuses_a_directory(self):
        c = object.__new__(OpenListClient)
        c.post = mock.Mock()
        c.fileInfo = mock.Mock(return_value={'is_dir': True})
        with self.assertRaises(IsADirectoryError):
            c.deleteFile('/target/', ['child'])
        c.post.assert_not_called()
