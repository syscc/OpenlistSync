"""Notification contracts: temporary SQLite databases and mocked transports only."""
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, unquote

from common import config, sqlInit
from common.LNG import G, set_context_lang
from service.mediaScraping import mediaScrapingService
from service.notify import notifyService as service, push
from service.syncJob import jobClient, taskService
from service.webhook import refreshService


class NotificationStorageTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'stage3.db')
        cfg = {'db': {'dbname': self.path}, 'server': {'password': 'fixture'}}
        patch = mock.patch.object(config, 'sysConfig', cfg)
        patch.start()
        self.addCleanup(patch.stop)

    def test_fresh_defaults_and_old_client_edits(self):
        sqlInit.init_sql()
        legacy = {'enable': 1, 'method': '7', 'params': {'token': 'fixture'}}
        service.addNewNotify(dict(legacy))
        row, = service.getNotifyList(True)
        self.assertEqual((0, None, 7), (row['onlyFailed'], row['remark'], row['method']))
        service.editNotify({**row, 'onlyFailed': 1, 'remark': '  on call  '})
        service.editNotify({**legacy, 'id': row['id']})
        row, = service.getNotifyList(True)
        self.assertEqual((1, 'on call', legacy['params']), (row['onlyFailed'], row['remark'], json.loads(row['params'])))
        service.editNotify({**row, 'remark': ''})
        self.assertIsNone(service.getNotifyList()[0]['remark'])
        service.updateNotifyStatus(row['id'], 0)
        self.assertEqual([], service.getNotifyList(True))

    def test_260730_migration_preserves_original_rows_and_is_repeatable(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                create table user_list(id integer primary key, userName text, passwd text, sqlVersion integer);
                insert into user_list values (1, 'admin', 'fixture-hash', 260731);
                create table notify(id integer primary key, enable integer, method integer, params text, createTime integer);
                insert into notify values (19, 1, 1, '{"sendKey":"fixture"}', 1234);
            """)
        for _ in range(2):
            sqlInit.init_sql()
            row, = service.getNotifyList(True)
            self.assertEqual((19, 0, None, 1234, '{"sendKey":"fixture"}'),
                             (row['id'], row['onlyFailed'], row['remark'], row['createTime'], row['params']))
        with sqlite3.connect(self.path) as db:
            self.assertEqual((sqlInit.SCHEMA_VERSION,), db.execute('select sqlVersion from user_list').fetchone())


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        self.advanced = {'url': 'https://example.test/$title?q=$content', 'method': 'PATCH',
                         'headers': 'X-Test: 1', 'contentType': 'application/json'}

    def test_invalid_settings_never_saved_or_sent(self):
        cases = [(5, {**self.advanced, **change}) for change in (
            {'url': 'file:///tmp'}, {'headers': '{"X-Test":"a\\nb"}'}, {'body': '{malformed'},
            {'method': 'UNKNOWN'}, {'contentType': 'text/html'}, {'url': 'https://$title.example.test/path'})]
        cases += [(6, {'push': 1}), (7, {'token': ' '}), (7, {'token': 't', 'template': 'bad'}),
                  (7, {'token': 't', 'channel': 'bad'}), (7, {'token': 't', 'callbackUrl': 'file:///tmp'}),
                  (8, {'pushkey': []}), (8, {'pushkey': 'k', 'url': 'ftp://host'})]
        configs = [{'method': m, 'params': p} for m, p in cases]
        configs += [{'method': 6, 'params': params} for params in (
            {'push': 'example.test/path'}, {'push': 'device', 'level': 'other'}, {'push': 'device', 'isArchive': 2})]
        configs += [{'method': 6, 'params': {'push': 'device'}, **change} for change in (
            {'onlyFailed': 2}, {'onlyFailed': False}, {'onlyFailed': 1.0}, {'onlyFailed': '0'}, {'remark': []})]
        with mock.patch.object(service, 'notifyMapper') as mapper, mock.patch('requests.sessions.Session.send') as send:
            for cfg in configs:
                for action in (service.addNewNotify, service.editNotify, service.testNotify):
                    with self.subTest(method=cfg['method'], action=action.__name__), self.assertRaises(ValueError):
                        action(cfg.copy())
            self.assertFalse(mapper.mock_calls)
            send.assert_not_called()

    def test_advanced_encodes_url_and_renders_once_in_each_body_format(self):
        title, content = 'A & /', '"你好"\n$title'
        for kind, body in [('application/json', '{"nested":["$content",true],"t":"$title"}'),
                           ('application/x-www-form-urlencoded', 'c: $content\nt: $title'),
                           ('text/plain', '$content - $title')]:
            params = dict(self.advanced, contentType=kind, body=body)
            with self.subTest(kind=kind), mock.patch('requests.request', return_value=mock.Mock(status_code=204)) as req:
                service.sendNotify({'method': 5, 'params': params}, title, content)
                method, url = req.call_args.args
                self.assertEqual(('PATCH', 'https://example.test/' + title + '?q=' + content), (method, unquote(url)))
                self.assertNotIn(' ', url)
                kwargs = req.call_args.kwargs
                self.assertEqual('1', kwargs['headers']['x-test'])
                self.assertEqual((10, 30), kwargs['timeout'])
                data = kwargs['data'].decode()
                if kind == 'application/json':
                    self.assertEqual({'nested': [content, True], 't': title}, json.loads(data))
                elif kind == 'text/plain':
                    self.assertEqual(content + ' - ' + title, data)
                else:
                    self.assertEqual({'c': [content], 't': [title]}, parse_qs(data))

    def test_push_wire_formats_and_delivery_result(self):
        cases = [(6, {'push': 'device', 'group': 'g', 'isArchive': 0}, {'code': 200}, 'https://api.day.app/device',
                  'json', dict(title='T', body='C', group='g', isArchive=0)),
                 (6, {'push': 'https://b.example/k'}, {'code': 200}, 'https://b.example/k',
                  'json', dict(title='T', body='C')),
                 (7, {'token': ' f '}, {'code': 200}, push.PUSHPLUS_URL, 'json',
                  dict(title='T', content='C', token='f', template='html', channel='wechat')),
                 (7, {'token': 'f', 'topic': 'q', 'channel': 'mail', 'template': 'markdown', 'to': 'r'},
                  {'code': 200}, push.PUSHPLUS_URL, 'json',
                  dict(title='T', content='C', token='f', template='markdown', channel='mail', topic='q', to='r'))]
        for url in (None, 'https://deer.example/notify'):
            cases.append((8, {'pushkey': ' f ', 'url': url}, {'code': 0, 'content': {'result': ['ok']}},
                          url or push.PUSHDEER_URL, 'data', dict(pushkey='f', text='T', desp='C', type='markdown')))
        cases.append((6, {'push': 'HTTPS://private.example/device'}, {'code': 200}, 'HTTPS://private.example/device',
                      'json', dict(title='T', body='C')))
        for method, params, result, url, form, payload in cases:
            response = mock.Mock(status_code=200)
            response.json.return_value = result
            with self.subTest(method=method), mock.patch('requests.post', return_value=response) as req:
                service.sendNotify({'method': method, 'params': params}, 'T', 'C')
                req.assert_called_once_with(url, **{form: payload}, timeout=(10, 30), allow_redirects=False)

    def test_channel_errors_never_return_transport_detail(self):
        marker = 'sensitive-fixture-marker'
        for method, params in [(5, self.advanced), (6, {'push': marker}), (7, {'token': marker}),
                               (8, {'pushkey': marker})]:
            target = 'requests.request' if method == 5 else 'requests.post'
            response = mock.Mock(status_code=200, text=marker)
            result = {'code': 42, 'message': marker, 'error': marker, 'msg': marker}
            bad = [(503, result)]
            if method != 5:
                bad += [(200, result), (200, []), (200, ValueError(marker))]
            if method == 8:
                bad += [(200, {'code': 0, 'content': {'result': x}}) for x in ([], None, 'not a list')]
                bad.append((200, {'code': False, 'content': {'result': ['ok']}}))
            cfg = {'method': method, 'params': params}
            with mock.patch(target, return_value=response) as req:
                for code, data in bad:
                    response.status_code = code
                    response.json.side_effect = data if isinstance(data, ValueError) else None
                    response.json.return_value = data
                    with self.subTest(method=method, code=code), self.assertRaises(ValueError) as exc:
                        service.testNotify(cfg)
                    self.assertEqual(G('notify_response_invalid'), str(exc.exception))
                req.side_effect = service.requests.Timeout(marker)
                with self.assertRaises(ValueError) as exc:
                    service.testNotify(cfg)
                self.assertEqual(G('notify_request_failed'), str(exc.exception))

    def test_manual_test_bypasses_filters_and_hides_http_trace(self):
        marker = 'test-device-only'
        cfg = {'method': 6, 'onlyFailed': 1, 'params': {'push': marker, 'notSendNull': True}}
        logger = logging.getLogger('urllib3.connectionpool')
        def deliver(url, **kwargs):
            logger.debug('fixture trace: %s', url)
            r = mock.Mock(status_code=200)
            r.json.return_value = {'code': 200}
            return r
        with self.assertLogs('urllib3', level='DEBUG') as logs, mock.patch('requests.post', side_effect=deliver) as req:
            service.sendNotify(cfg, 'T', 'C', True)
            req.assert_not_called()
            service.testNotify(cfg)
            req.assert_called_once()
            logger.debug('unrelated trace')
        self.assertEqual(['DEBUG:urllib3.connectionpool:unrelated trace'], logs.output)


class EventFilterTests(unittest.TestCase):
    def setUp(self):
        set_context_lang('en')
        self.channels = [{'id': 1, 'onlyFailed': 1}, {'id': 2}]
        for attr, kwargs in [('getNotifyList', {'return_value': self.channels}), ('sendNotify', {})]:
            patch = mock.patch.object(service, attr, **kwargs)
            setattr(self, attr, patch.start())
            self.addCleanup(patch.stop)

    def assert_delivered(self, failed):
        self.assertEqual(self.channels if failed else self.channels[1:],
                         [call.args[0] for call in self.sendNotify.call_args_list])
        self.sendNotify.reset_mock()

    def test_submit_skips_failure_only(self):
        client = SimpleNamespace(job={'enable': 1, 'srcPath': '/src', 'dstPath': '/dst'}, jobId=1)
        with mock.patch.object(jobClient.jobMapper, 'addJobTask', return_value=2), mock.patch.object(jobClient, 'JobTask'):
            self.assertTrue(jobClient.JobClient.doJob(client, lockAcquired=True))
        self.assert_delivered(False)

    def test_task_and_media_outcomes_and_silent_retry(self):
        with mock.patch.object(taskService, 'jobMapper') as mapper, mock.patch.object(taskService, 'jobLinkMapper'), \
                mock.patch.object(taskService.threading, 'Thread') as th:
            mapper.getJobByTaskId.return_value = {'remark': '', 'srcPath': '/src', 'dstPath': '/dst'}
            for status, fail, alert in [(2, 0, False), (2, 1, True), (3, 0, True), (4, 0, False), (5, 0, True),
                                        (6, 0, True), (7, 0, False), (7, 1, True)]:
                with self.subTest(status=status, fail=fail):
                    counts = {'allNum': fail, 'successNum': 0, 'failNum': fail}
                    with mock.patch.object(taskService, 'getCuTaskNum', return_value=counts):
                        if status in (2, 3):
                            with mock.patch.object(taskService.jobLinkMapper, 'finishAndEnqueue', return_value=True):
                                taskService.updateJobTaskStatus(1, status)
                        else:
                            taskService.updateJobTaskStatus(1, status)
                        self.assert_delivered(alert)
                        self.getNotifyList.reset_mock()
                        th.reset_mock()
                        taskService.updateJobTaskStatus(1, status, silent=True)
                        self.getNotifyList.assert_not_called()
                        self.sendNotify.assert_not_called()
                        th.assert_not_called()
                    mediaScrapingService._send_task_notify({'taskName': 'media', 'status': status, 'failNum': fail})
                    self.assert_delivered(alert)

    def test_refresh_uses_its_own_outcome(self):
        job = {'openlistId': 1, 'remark': 'title', 'srcPath': '/src/title', 'dstPath': '/dst/title'}
        env = {'SYNC_MOV_TARGETS': '/dst', 'SYNC_REFRESH_MOV': '/dst'}
        for ok, status in [(True, 3), (False, 2)]:
            with self.subTest(ok=ok), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(refreshService, '_recent_refresh', {}), \
                    mock.patch.object(refreshService.openlistService, 'getClientById'), \
                    mock.patch.object(refreshService, '_refresh_path', return_value=(ok, 'error')):
                refreshService.refresh_after_task(job, status)
                self.assert_delivered(not ok)


if __name__ == '__main__':
    unittest.main()
