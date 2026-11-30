"""Exercise stage-3 endpoints through the production application factory."""
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock

from tornado.testing import AsyncHTTPTestCase
from apscheduler.schedulers.background import BackgroundScheduler

from common import config, sqlInit
from common.LNG import set_context_lang
from common.httpApp import make_app
from service.system import apiKey
from mapper import userMapper
from service.syncJob import jobClient, jobService


class ProductionAppStage3RouteTests(AsyncHTTPTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.old_cwd)
        Path('data').mkdir()
        # Session resolution must use this test's database, not another test's cached admin.
        users_patch = mock.patch.object(userMapper, 'users', {})
        users_patch.start()
        self.addCleanup(users_patch.stop)
        self.env_patch = mock.patch.dict(os.environ, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.config_patch = mock.patch.object(config, 'sysConfig', None)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        set_context_lang('en')
        self.password = sqlInit.init_sql()
        super().setUp()

    def get_app(self):
        server = config.getConfig()['server']
        with mock.patch.object(apiKey, 'init', side_effect=AssertionError('app construction must not write schema')) as init:
            app = make_app(server, front_dir=self.tmp.name)
            init.assert_not_called()
        return app

    def fetch_json(self, path, method='GET', body=None, headers=None):
        request_headers = {'Accept-Language': 'en', **(headers or {})}
        response = self.fetch(path, method=method, body=body, headers=request_headers)
        return response, json.loads(response.body)

    def test_production_factory_registers_settings_api_key_and_links_routes(self):
        response, login = self.fetch_json('/svr/noAuth/login', method='POST',
                                          body=json.dumps({'userName': 'admin', 'passwd': self.password}),
                                          headers={'Content-Type': 'application/json'})
        self.assertEqual((response.code, login['code']), (200, 200))
        cookie = response.headers['Set-Cookie'].split(';', 1)[0]
        headers = {'Cookie': cookie}

        _, engines = self.fetch_json('/svr/openlist', headers=headers)
        builtin, = engines['data']
        self.assertEqual(('builtin', 'builtin', 1), tuple(builtin[k] for k in ('engineType', 'systemKey', 'protected')))
        self.assertNotIn('token', builtin)
        _, types = self.fetch_json('/svr/storage?types=1', headers=headers)
        self.assertIn('local', types['data'])
        _, mounts = self.fetch_json('/svr/storage?engineId=' + str(builtin['id']), headers=headers)
        self.assertEqual([], mounts['data'])
        _, denied = self.fetch_json('/svr/storage?types=1')
        self.assertEqual(401, denied['code'])

        response, settings = self.fetch_json('/svr/settings', headers=headers)
        self.assertEqual(response.code, 200)
        self.assertEqual(settings['data']['source_full_scan_days'], 15)

        response, status = self.fetch_json('/svr/settings/api-key?scope=general', headers=headers)
        self.assertEqual(response.code, 200)
        self.assertEqual(status['data'], {'enabled': False})

        response, links = self.fetch_json('/svr/job/links', headers=headers)
        self.assertEqual(response.code, 200)
        self.assertEqual(links['data'], {'jobs': [], 'rules': []})

    def test_bulk_toggle_reports_partial_result_skips_manual_and_rejects_execution_key(self):
        db = config.getConfig()['db']['dbname']
        with sqlite3.connect(db) as conn:
            conn.executemany('insert into job(id,isCron,interval,enable) values(?,?,?,?)',
                             [(41, 0, 1440, 0), (42, 2, None, 1), (43, 0, None, 0)])
            user, = conn.execute('select id from user_list').fetchone()
        admin = {'Authorization': apiKey.change('enable', user, 'general')['key']}
        execute = {'Authorization': apiKey.change('enable', user, 'execute')['key']}
        scheduler = BackgroundScheduler()
        scheduler.start(paused=True)
        self.addCleanup(scheduler.shutdown)
        with mock.patch.object(jobService, 'jobClientList', {}), mock.patch.object(jobClient, 'getScheduler', return_value=scheduler):
            with self.assertLogs(level='ERROR'):
                _, on = self.fetch_json('/svr/job', method='PUT', body=json.dumps({'pause': False}), headers=admin)
            self.assertEqual({'changed': 1, 'failed': [43]}, on['data'])
            denied, _ = self.fetch_json('/svr/job', method='PUT', body=json.dumps({'pause': True}), headers=execute)
            self.assertEqual(401, denied.code)
            with sqlite3.connect(db) as conn:
                self.assertEqual([(1,), (1,), (0,)], conn.execute('select enable from job order by id').fetchall())
            _, off = self.fetch_json('/svr/job', method='PUT', body=json.dumps({'pause': True}), headers=admin)
            self.assertEqual({'changed': 1, 'failed': []}, off['data'])
            with sqlite3.connect(db) as conn:
                self.assertEqual([(0,), (1,), (0,)], conn.execute('select enable from job order by id').fetchall())
