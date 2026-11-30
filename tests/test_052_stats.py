import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import tornado.testing

from apiServer.sync_stats import StatsStore, make_stats_app
from common import config
from service.system import syncStats


class StatsEndpoints(tornado.testing.AsyncHTTPTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = StatsStore(os.path.join(self.temp.name, 'receiver.sqlite3'))
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.temp.cleanup()

    def get_app(self):
        return make_stats_app(self.store)

    def test_add_totals_and_reject_invalid_payloads_without_logging_body_or_ip(self):
        headers = {'Content-Type': 'application/json'}
        response = self.fetch('/v1/stats', method='POST', headers=headers, body='{"files":2,"bytes":17}')
        self.assertEqual(204, response.code)
        self.assertEqual({'files': '2', 'bytes': '17'}, json.loads(self.fetch('/v1/stats').body))
        for body in ('{"files":true,"bytes":1}', '{"files":-1,"bytes":1}',
                     '{"files":1,"bytes":1,"extra":"secret"}', 'x' * 257):
            result = self.fetch('/v1/stats', method='POST', headers=headers, body=body)
            self.assertIn(result.code, (400, 413))

    def test_stats_store_persists_only_aggregate_totals(self):
        self.store.add(3, 42)
        self.assertEqual({'files': '3', 'bytes': '42'}, StatsStore(self.store.database).get())
        with open(self.store.database, 'rb') as db_file:
            self.assertNotIn(b'secret', db_file.read())


class StatsConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.temp.name)
        self.ini = os.path.join(self.temp.name, 'config.ini')
        os.mkdir('data')
        self.old = config.CONFIG_PATH
        config.CONFIG_PATH = self.ini
        config.sysConfig = None
        self.patch = mock.patch.dict(os.environ, {}, clear=True)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        config.CONFIG_PATH = self.old
        config.sysConfig = None
        os.chdir(self.old_cwd)
        self.temp.cleanup()

    def test_opt_in_precedence_strict_boolean_and_online_update(self):
        self.assertIs(False, config.getSettings()['anonymous_stats'])
        os.environ['OPENLISTSYNC_ANONYMOUS_STATS'] = 'true'
        config.sysConfig = None
        self.assertIs(True, config.getSettings()['anonymous_stats'])
        with open(self.ini, 'w') as ini:
            ini.write('[OpenlistSync]\nanonymous_stats=false\n')
        config.sysConfig = None
        self.assertIs(False, config.getSettings()['anonymous_stats'])
        with open(self.ini, 'w') as ini:
            ini.write('[OpenlistSync]\nanonymous_stats=perhaps\n')
        config.sysConfig = None
        with self.assertLogs(level='WARNING'):
            self.assertIs(True, config.getSettings()['anonymous_stats'])
        self.assertIs(False, config.updateSettings({'anonymous_stats': False})['anonymous_stats'])
        with self.assertRaises(ValueError):
            config.updateSettings({'anonymous_stats': 1})

    def test_disabled_reporting_never_starts_worker_or_connects(self):
        config.sysConfig = None
        with mock.patch.object(config, 'getConfig', side_effect=AssertionError('unexpected configuration I/O')), \
                mock.patch.object(syncStats.threading, 'Thread') as thread, \
                mock.patch.object(syncStats, 'HTTPSConnection') as session:
            syncStats.report([{'status': 2, 'type': 0, 'fileSize': 12}])
            thread.assert_not_called()
            session.assert_not_called()

    def test_consent_sends_anonymous_payload_to_fixed_https_without_redirects(self):
        config.sysConfig = None
        config.getConfig()['server']['anonymous_stats'] = True
        with mock.patch.object(syncStats, 'HTTPSConnection') as connection, \
                mock.patch.object(syncStats.threading, 'Thread') as thread:
            syncStats.report([{'status': 2, 'type': 0, 'isPath': 0, 'fileSize': 12, 'srcPath': '/private'}])
            worker = thread.call_args.kwargs
            self.assertTrue(worker['daemon'])
            worker['target'](*worker['args'])
        self.assertEqual(('taoapi.dr34m.cn',), connection.call_args.args)
        req = connection.return_value.request
        req.assert_called_once_with('POST', '/v1/stats', body=json.dumps({'files': 1, 'bytes': 12}),
                                    headers={'Content-Type': 'application/json'})

    def test_payload_contains_only_succeeded_regular_copy_move_totals(self):
        config.sysConfig = None
        config.getConfig()['server']['anonymous_stats'] = True
        with mock.patch.object(syncStats.threading, 'Thread') as thread, mock.patch.object(syncStats, 'HTTPSConnection') as connection:
            syncStats.report([
                {'status': 2, 'type': 0, 'isPath': 0, 'fileSize': 12},
                {'status': 2, 'type': 2, 'isPath': 0, 'fileSize': 5},
                {'status': 7, 'type': 0, 'isPath': 0, 'fileSize': 99},
                {'status': 2, 'type': 1, 'isPath': 0, 'fileSize': 40},
                {'status': 2, 'type': 0, 'isPath': 1, 'fileSize': 10},
            ])
            worker = thread.call_args.kwargs
            worker['target'](*worker['args'])
            self.assertEqual({'files': 2, 'bytes': 17}, json.loads(connection.return_value.request.call_args.kwargs['body']))

    def test_reenabling_does_not_send_a_previously_queued_report(self):
        config.updateSettings({'anonymous_stats': True})
        with mock.patch.object(syncStats.threading, 'Thread') as thread, mock.patch.object(syncStats, 'HTTPSConnection') as connection:
            syncStats.report([{'status': 2, 'isPath': 0, 'type': 0, 'fileSize': 10}])
            worker = thread.call_args.kwargs
            config.updateSettings({'anonymous_stats': False})
            config.updateSettings({'anonymous_stats': True})
            worker['target'](*worker['args'])
            connection.assert_not_called()

    def submit_report(self, pool):
        self.assertTrue(syncStats._slots.acquire(False))
        return pool.submit(syncStats._send,
                           [{'status': 2, 'isPath': 0, 'type': 0, 'fileSize': 10}],
                           config.anonymousStatsConsent())
    def test_consent_is_rechecked_after_payload_preparation(self):
        config.updateSettings({'anonymous_stats': True})
        consent = config.anonymousStatsConsent()
        self.assertTrue(config.startAnonymousStatsRequest(consent, lambda: 'sent'))
        config.updateSettings({'anonymous_stats': False})
        self.assertFalse(config.startAnonymousStatsRequest(consent, lambda: self.fail('send revoked report')))

    def test_prepared_report_does_not_post_after_revoke_or_reenable(self):
        for reenable in (False, True):
            with self.subTest(reenable=reenable):
                config.updateSettings({'anonymous_stats': True})
                preparing, release = threading.Event(), threading.Event()

                def serialize(payload):
                    preparing.set()
                    if not release.wait(5):
                        raise TimeoutError('serializer not released')
                    return json.dumps(payload)

                with mock.patch.object(syncStats, 'json') as encoder, mock.patch.object(syncStats, 'HTTPSConnection') as https, \
                        ThreadPoolExecutor(2) as pool:
                    encoder.dumps.side_effect = serialize
                    worker = self.submit_report(pool)
                    try:
                        self.assertTrue(preparing.wait(2))
                        pool.submit(config.updateSettings, {'anonymous_stats': False}).result(timeout=2)
                        if reenable:
                            config.updateSettings({'anonymous_stats': True})
                    finally:
                        release.set()
                    worker.result(timeout=2)
                    https.return_value.request.assert_not_called()
                    https.return_value.getresponse.assert_not_called()

    def test_opt_out_during_tls_sends_no_post(self):
        config.updateSettings({'anonymous_stats': True})
        connecting, release = threading.Event(), threading.Event()
        with mock.patch.object(syncStats, 'HTTPSConnection') as https, ThreadPoolExecutor(2) as pool:
            def connect():
                connecting.set()
                release.wait(5)
            https.return_value.connect.side_effect = connect
            worker = self.submit_report(pool)
            try:
                self.assertTrue(connecting.wait(2))
                self.assertFalse(pool.submit(config.updateSettings, {'anonymous_stats': False}).result(timeout=2)['anonymous_stats'])
            finally:
                release.set()
            worker.result(timeout=2)
            https.return_value.request.assert_not_called()

    def test_opt_out_orders_with_post_write_but_not_response(self):
        config.updateSettings({'anonymous_stats': True})
        writing, release_write = threading.Event(), threading.Event()
        reading, release_response = threading.Event(), threading.Event()
        contention = threading.Event()
        lock = config._STATS_SEND_LOCK

        class ObservedGate:
            def __enter__(self):
                if not lock.acquire(False):
                    contention.set()
                    lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        with mock.patch.object(config, '_STATS_SEND_LOCK', ObservedGate()), \
                mock.patch.object(syncStats, 'HTTPSConnection') as https, ThreadPoolExecutor(3) as pool:
            def request(*args, **kwargs):
                writing.set()
                release_write.wait(5)

            def response():
                reading.set()
                release_response.wait(5)
                return mock.Mock()

            peer = https.return_value
            peer.request.side_effect, peer.getresponse.side_effect = request, response
            worker = self.submit_report(pool)
            try:
                self.assertTrue(writing.wait(2))
                revoke = pool.submit(config.updateSettings, {'anonymous_stats': False})
                self.assertTrue(contention.wait(2), 'revocation must serialize with the POST write')
                self.assertEqual(3, pool.submit(config.updateSettings, {'timeout': 3}).result(timeout=2)['timeout'])
                release_write.set()
                self.assertTrue(reading.wait(2))
                self.assertFalse(revoke.result(timeout=2)['anonymous_stats'])
                self.assertFalse(worker.done())
            finally:
                release_write.set()
                release_response.set()
            worker.result(timeout=2)
            peer.request.assert_called_once()
            peer.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
