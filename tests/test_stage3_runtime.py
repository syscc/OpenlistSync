"""Runtime settings use a private working directory, INI and SQLite fixtures."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tornado.testing import AsyncHTTPTestCase
from tornado.web import Application

from common import config, sqlInit
from controller.settingsController import Settings
from controller.systemController import Login
from service.system import logJobService


DEFAULTS = {'task_save': 0, 'timeout': 72, 'source_full_scan_days': 15,
            'aliyun_auth_server': 'https://taoapi.dr34m.cn', 'anonymous_stats': False}


class PrivateData:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        Path('data').mkdir()
        self.ini = Path('data/config.ini')
        for patch in (mock.patch.dict(os.environ, clear=True), mock.patch.object(config, 'sysConfig', None)):
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()


class RuntimeSettingsTests(PrivateData, unittest.TestCase):
    def test_defaults_and_noop_do_not_create_config_ini(self):
        self.assertEqual(DEFAULTS, config.getSettings())
        config.getSettings()['timeout'] = 25
        with mock.patch.object(config.os, 'replace') as replace:
            self.assertEqual(DEFAULTS, config.updateSettings(DEFAULTS))
            replace.assert_not_called()
        self.assertFalse(self.ini.exists())

    def test_file_env_default_priority_and_partial_save(self):
        os.environ.update(OPENLISTSYNC_TASK_TIMEOUT='bad', OPENLISTSYNC_TIMEOUT='24',
                          OPENLISTSYNC_ALIYUN_AUTH_SERVER='https://env.example', OPENLISTSYNC_TASK_SAVE='3',
                          OPENLISTSYNC_SOURCE_FULL_SCAN_DAYS='0.75')
        self.ini.write_text('[OpenlistSync]\nTIMEOUT=-1\nAliyun_Auth_Server=\ntask_save=4\n')
        expected = {**DEFAULTS, 'timeout': 24, 'task_save': 4, 'source_full_scan_days': 0.75,
                    'aliyun_auth_server': 'https://env.example'}
        with self.assertLogs(level='WARNING'):
            self.assertEqual(expected, config.getSettings())
        updated = config.updateSettings({**expected, 'timeout': 10})
        self.assertEqual({**expected, 'timeout': 10}, updated)
        self.assertEqual('[OpenlistSync]\nTIMEOUT=10\nAliyun_Auth_Server=\ntask_save=4\n', self.ini.read_text())
        config.sysConfig = None
        os.environ.update(OPENLISTSYNC_TIMEOUT='8', OPENLISTSYNC_ALIYUN_AUTH_SERVER='https://next.example')
        with self.assertLogs(level='WARNING'):
            self.assertEqual({**updated, 'aliyun_auth_server': 'https://next.example'}, config.getSettings())

    def test_only_requested_values_change_even_with_comments_aliases_and_continuations(self):
        original = (b'; docs\r\n[DEFAULT]\r\nMixed=default\r\n[OpenlistSync] ; kept\r\n'
                    b'Port=9000 # keep me\r\n' + b'Password=' + b'example%text\r\n'
                    b'TASK_Timeout : 72  ; hours\r\nTimeout=72\r\nCustom=first\r\n'
                    b'  timeout=do-not-change ; continuation\r\n[elsewhere]\r\nTiMeOut=99')
        self.ini.write_bytes(original)
        self.ini.chmod(0o640)
        self.assertEqual(9000, config.getConfig()['server']['port'])
        update = {'timeout': 6, 'source_full_scan_days': 0.25}
        self.assertEqual({**DEFAULTS, **update}, config.updateSettings(update))
        expected = original.replace(b': 72  ;', b': 6  ;').replace(b'Timeout=72', b'Timeout=6')
        expected = expected.replace(b'[elsewhere]', b'source_full_scan_days=0.25\r\n[elsewhere]')
        self.assertEqual(expected, self.ini.read_bytes())
        self.assertEqual(0o640, self.ini.stat().st_mode & 0o777)
        config.sysConfig = None
        self.assertEqual({**DEFAULTS, **update}, config.getSettings())
        self.assertEqual('example%text', config.getConfig()['server']['password'])
        self.assertEqual('first\ntimeout=do-not-change', os.environ['Custom'])

    def test_declared_options_override_inherited_aliases_after_save(self):
        original = '[DEFAULT]\ntimeout=3\ntask_timeout=6\n[OpenlistSync]\nPort=9000\n'
        self.ini.write_text(original)
        self.assertEqual(6, config.getSettings()['timeout'])
        config.updateSettings({'timeout': 8})
        self.assertEqual(original + 'timeout=8\n', self.ini.read_text())
        config.sysConfig = None
        self.assertEqual(8, config.getSettings()['timeout'])

    def test_create_only_one_option_and_keep_other_section(self):
        self.ini.write_text('[other]\nTimeout=80')
        url = 'https://auth.example:8443/path%20name'
        self.assertEqual(url, config.updateSettings({'aliyun_auth_server': url + '/'})['aliyun_auth_server'])
        self.assertEqual('[other]\nTimeout=80\n[OpenlistSync]\naliyun_auth_server=' + url + '\n', self.ini.read_text())
        config.sysConfig = None
        self.assertEqual(url, config.getSettings()['aliyun_auth_server'])

    def test_reject_invalid_without_partial_write_or_network(self):
        invalid = [None, [], {}, {'log_save': 1}, {'timeout': True}, {'timeout': -1}, {'timeout': 2.5},
                   {'timeout': 2**31}, {'task_save': '5'}, {'source_full_scan_days': -0.1},
                   {'source_full_scan_days': False}, {'source_full_scan_days': float('nan')},
                   {'source_full_scan_days': float('inf')}, {'source_full_scan_days': 10**400}]
        for url in (None, '', 'file:///opt', 'http://auth.example', 'http://localhost.example',
                    'https://u:p@host', 'https://@host', 'https://host?q=1', 'https://host?',
                    'https://host#', 'https:///path', 'https://host:65536', 'https://host:notaport',
                    'https://a b', 'https://host\n/path', 'https://host\\else', 'https://[::1]suffix',
                    'https://host/a%z', 'https://host/<tag>'):
            invalid.append({'task_save': 1, 'aliyun_auth_server': url})
        with mock.patch('socket.getaddrinfo') as resolve:
            for values in invalid:
                with self.subTest(values=values), self.assertRaises(ValueError):
                    config.updateSettings(values)
            self.assertFalse(self.ini.exists())
            self.assertEqual(DEFAULTS, config.getSettings())
            for url in ('http://127.0.0.1:80', 'http://[::1]:80', 'http://localhost/path', 'https://auth.example'):
                self.assertEqual(url, config.updateSettings({'aliyun_auth_server': url})['aliyun_auth_server'])
            resolve.assert_not_called()

    def test_io_failure_keeps_original_and_memory(self):
        self.ini.write_text('[OpenlistSync]\ntask_timeout=8\n')
        original = self.ini.read_bytes()
        before = config.getSettings()
        for operation in ('fsync', 'replace'):
            with mock.patch.object(config.os, operation, side_effect=OSError('fixture')), self.assertRaises(OSError):
                config.updateSettings({'task_save': 6, 'timeout': 10})
            self.assertEqual(before, config.getSettings())
            self.assertEqual(original, self.ini.read_bytes())
            self.assertFalse(list(self.ini.parent.glob('config-*.ini')))

    def test_concurrent_disjoint_updates_both_survive_restart(self):
        updates = {'timeout': 9, 'task_save': 6, 'source_full_scan_days': 0.5}
        barrier = threading.Barrier(len(updates))

        def update(pair):
            barrier.wait(timeout=5)
            return config.updateSettings(dict([pair]))

        with ThreadPoolExecutor(len(updates)) as pool:
            results = list(pool.map(update, updates.items()))
        for result in results:
            self.assertEqual(DEFAULTS.keys(), result.keys())
        self.assertEqual({**DEFAULTS, **updates}, config.getSettings())
        config.sysConfig = None
        self.assertEqual({**DEFAULTS, **updates}, config.getSettings())

    def test_zero_to_enabled_retention_waits_for_next_scheduled_tick(self):
        self.ini.write_text('[OpenlistSync]\nlog_save=0\ntask_save=0\n')
        db = sqlite3.connect(config.getConfig()['db']['dbname'])
        self.addCleanup(db.close)
        db.executescript('create table job_task(id integer primary key, runTime integer);'
                         'create table job_task_item(taskId integer); insert into job_task_item values(1),(2);')
        db.executemany('insert into job_task values(?,?)', [(1, 1000), (2, int(time.time()))])
        db.commit()
        with mock.patch.object(logJobService, 'startChangeScheduler'), mock.patch.object(logJobService, 'BackgroundScheduler') as scheduler:
            logJobService.startJob()
            scheduler.return_value.add_job.assert_called_once_with(logJobService.logClearJob, 'cron', hour=0, minute=0, second=10)
            scheduler.return_value.start.assert_called_once_with()
        config.updateSettings({'task_save': 7})
        self.assertEqual([(1,), (2,)], db.execute('select id from job_task order by id').fetchall())
        scheduled_job = scheduler.return_value.add_job.call_args.args[0]
        scheduled_job()
        self.assertEqual([(2,)], db.execute('select id from job_task').fetchall())
        self.assertEqual([(2,)], db.execute('select taskId from job_task_item').fetchall())


class SettingsHandlerTests(PrivateData, AsyncHTTPTestCase):
    def get_app(self):
        return Application([(r'/svr/settings', Settings), (r'/svr/noAuth/login', Login)], cookie_secret='runtime-fixture')

    def test_authentication_response_and_sanitized_failure(self):
        credentials = {'userName': 'admin', 'passwd': sqlInit.init_sql()}
        path = '/svr/settings'
        for method, body in (('GET', None), ('PUT', '{"settings":{"task_save":5}}')):
            response = self.fetch(path, method=method, body=body)
            self.assertEqual(401, json.loads(response.body)['code'])
        self.assertFalse(self.ini.exists())
        login = self.fetch('/svr/noAuth/login', method='POST', body=json.dumps(credentials))
        self.assertEqual(200, json.loads(login.body)['code'])
        headers = {'Cookie': login.headers['Set-Cookie'].split(';')[0], 'Accept-Language': 'en'}
        self.assertEqual(DEFAULTS, json.loads(self.fetch(path, headers=headers).body)['data'])
        valid = json.dumps({'settings': {'timeout': 3}})
        saved = self.fetch(path, method='PUT', body=valid, headers=headers)
        self.assertEqual({**DEFAULTS, 'timeout': 3}, json.loads(saved.body)['data'])
        original = self.ini.read_bytes()
        for invalid in ({'timeout': 4}, {'settings': {'port': 9}}, {'settings': {'timeout': 9}, 'port': 8}):
            with self.assertLogs(level='ERROR'):
                bad = self.fetch(path, method='PUT', body=json.dumps(invalid), headers=headers)
            self.assertEqual(500, json.loads(bad.body)['code'])
            self.assertIsNone(json.loads(bad.body)['data'])
        self.assertEqual(original, self.ini.read_bytes())
        self.ini.write_text('[OpenlistSync]\nfixture-line-not-to-return\n')
        with self.assertLogs(level='ERROR') as logs:
            bad = self.fetch(path, method='PUT', body='{"settings":{"timeout":4}}', headers=headers)
        self.assertEqual(500, json.loads(bad.body)['code'])
        self.assertNotIn(b'fixture-line-not-to-return', bad.body)
        self.assertNotIn('fixture-line-not-to-return', '\n'.join(logs.output))
        self.assertEqual(3, config.getSettings()['timeout'])
