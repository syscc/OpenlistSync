"""Isolated HTTP auth contract: throwaway credentials/database, no live jobs or storage."""
import json
import os
import secrets
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tornado.testing import AsyncHTTPTestCase
from tornado.web import Application, create_signed_value, decode_signed_value

from common import config
from common.LNG import set_context_lang
from common.commonUtils import hashPasswd
from controller import jobController, systemController
from controller.baseController import cookieName
from mapper import userMapper
from service.system import apiKey, userService


class Stage3AuthTests(AsyncHTTPTestCase):
    def setUp(self):
        set_context_lang('en')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp.name)
        Path('data').mkdir()
        self.db = str(Path(self.tmp.name) / 'stage3.db')
        self.secret = secrets.token_hex(32)
        self.password = secrets.token_urlsafe(20)
        self.hash = hashPasswd(self.password)
        cfg = mock.patch.object(config, 'sysConfig', {'db': {'dbname': self.db},
                                'server': {'passwdStr': self.secret, 'expires': 2}})
        cfg.start()
        self.addCleanup(cfg.stop)
        for mapping in (userMapper.users, userService.ERR_PWD):
            patch = mock.patch.dict(mapping, clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        with sqlite3.connect(self.db) as conn:
            conn.execute('create table user_list(id integer primary key, userName text, passwd text, '
                         'createTime integer, sqlVersion integer)')
            conn.executemany('insert into user_list values(?, ?, ?, 1, 260731)',
                             [(1, 'admin', self.hash), (2, 'other', self.hash)])
            apiKey.initSchema(conn.cursor())
            apiKey.initSchema(conn.cursor())
        super().setUp()

    def get_app(self):
        return Application([
            (r'/svr/noAuth/login', systemController.Login),
            (r'/svr/settings/api-key', systemController.ApiKey),
            (r'/svr/job', jobController.Job),
            (r'/alias', jobController.Job),
            (r'/svr/user', systemController.User),
        ], cookie_secret=self.secret)

    def request_json(self, path, method='GET', data=None, cookie=None, key=None, headers=None):
        headers = dict(headers or {}, **{'Content-Type': 'application/json', 'Accept-Language': 'en'})
        if cookie:
            headers['Cookie'] = cookie
        if key is not None:
            headers['Authorization'] = key
        response = self.fetch(path, method=method, headers=headers,
                              body=json.dumps(data) if data is not None else None)
        return response, json.loads(response.body)

    def session(self):
        response, result = self.request_json('/svr/noAuth/login', 'POST',
                                             {'userName': 'admin', 'passwd': self.password})
        self.assertEqual(result['code'], 200)
        self.assertEqual(set(result['data']), {'id', 'userName', 'createTime'})
        return response.headers['Set-Cookie'].split(';', 1)[0]

    def change(self, cookie, scope, action):
        response, result = self.request_json('/svr/settings/api-key', 'PUT',
                                             {'scope': scope, 'action': action}, cookie=cookie)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return result

    def test_key_lifecycle_only_reveals_plaintext_when_generated(self):
        cookie = self.session()
        for scope, table in [('general', 'api_key'), ('execute', 'execution_api_key')]:
            with self.subTest(scope=scope):
                route = '/svr/settings/api-key?scope=' + scope
                self.assertEqual(self.request_json(route, cookie=cookie)[1]['data'], {'enabled': False})
                with self.assertLogs(level='ERROR'):
                    self.assertEqual(self.change(cookie, scope, 'reset')['code'], 500)
                key = self.change(cookie, scope, 'enable')['data']['key']
                self.assertEqual(self.change(cookie, scope, 'enable')['data'], {'enabled': True})
                self.assertEqual(self.request_json(route, cookie=cookie)[1]['data'], {'enabled': True})
                with sqlite3.connect(self.db) as conn:
                    row = conn.execute(f'select * from {table}').fetchone()
                self.assertEqual(row[:2], (1, 1))
                self.assertTrue(row[2] == apiKey._digest(key))
                self.assertFalse(key in str(row))
                rotated = self.change(cookie, scope, 'reset')['data']['key']
                self.assertFalse(key == rotated)
                self.assertEqual(self.request_json('/svr/user', key=key, cookie=cookie)[1]['code'], 401)
                self.assertTrue(apiKey.resolveUser(rotated, scope) is not None)
                self.assertEqual(self.change(cookie, scope, 'disable')['data'], {'enabled': False})
                self.assertTrue(apiKey.resolveUser(rotated, scope) is None)
                self.assertEqual(self.change(cookie, scope, 'disable')['data'], {'enabled': False})

    def test_general_key_is_admin_but_never_mints_rename_cookie(self):
        cookie = self.session()
        key = self.change(cookie, 'general', 'enable')['data']['key']
        self.assertEqual(self.request_json('/svr/user', key=key)[1]['data']['id'], 1)
        response, result = self.request_json('/svr/user', 'PUT', {'userName': 'api user'}, key=key, cookie=cookie)
        self.assertEqual(result['data'], {'id': 1, 'userName': 'api user', 'createTime': 1})
        self.assertNotIn('Set-Cookie', response.headers)
        self.assertEqual(self.request_json('/svr/user', cookie=cookie)[1]['code'], 401)
        self.assertEqual(self.request_json('/svr/user?api_key=not-a-credential')[1]['code'], 401)
        self.assertEqual(self.request_json('/svr/user', key='', cookie=cookie)[1]['code'], 401)

    def test_execute_key_only_allows_typed_immediate_manual_job(self):
        cookie = self.session()
        key = self.change(cookie, 'execute', 'enable')['data']['key']
        with mock.patch.object(jobController.jobService, 'doAllJobManual') as run_all, \
                mock.patch.object(jobController.jobService, 'doJobManual') as run_one:
            for payload in ({'pause': None}, {'pause': None, 'id': 7}):
                self.assertEqual(self.request_json('/svr/job', 'PUT', payload, key=key)[1]['code'], 200)
            invalid = [('/svr/job', 'GET', None), ('/svr/job', 'POST', {'pause': None}),
                       ('/svr/job?abort=1', 'PUT', {'pause': None}),
                       ('/svr/job?pause=true', 'PUT', {'pause': None}),
                       ('/alias', 'PUT', {'pause': None}), ('/svr/user', 'GET', None),
                       ('/svr/noAuth/login', 'DELETE', None), ('/svr/settings/api-key', 'GET', None)]
            for payload in ({}, {'pause': True}, {'pause': False}, {'pause': 'null'},
                            {'pause': None, 'id': 1, '__user': {}}, {'pause': None, 'act': 'run'}):
                invalid.append(('/svr/job', 'PUT', payload))
            for invalid_id in ('1', 0, -1, None, True, 1.5, []):
                invalid.append(('/svr/job', 'PUT', {'pause': None, 'id': invalid_id}))
            for path, method, data in invalid:
                with self.subTest(path=path, method=method, data=data):
                    response, result = self.request_json(path, method, data, cookie=cookie, key=key)
                    self.assertEqual((response.code, result['code']), (401, 401))
                    self.assertNotIn('Set-Cookie', response.headers)
            run_all.assert_called_once_with()
            run_one.assert_called_once_with(7)

    def test_rename_reissues_only_valid_cookie_and_rejects_duplicate_or_invalid_name(self):
        cookie = self.session()
        for name in ('', '  ', 'bad\x00name', 'x' * 65, 'bad\u202ename', None, 'other'):
            with self.assertLogs(level='ERROR'):
                _, result = self.request_json('/svr/user', 'PUT', {'userName': name}, cookie=cookie)
                self.assertEqual(result['code'], 500)
        with self.assertLogs(level='ERROR'):
            _, invalid = self.request_json('/svr/user', 'PUT', {'id': 2, 'userName': 'invalid'}, cookie=cookie)
            self.assertEqual(invalid['code'], 500)
        name = '新' * 64
        response, result = self.request_json('/svr/user', 'PUT', {'userName': name}, cookie=cookie)
        self.assertEqual(result['data']['userName'], name)
        fresh = response.headers['Set-Cookie'].split(';', 1)[0]
        self.assertEqual(self.request_json('/svr/user', cookie=fresh)[1]['data']['userName'], name)
        self.assertEqual(self.request_json('/svr/user', cookie=cookie)[1]['code'], 401)
        self.assertEqual(userMapper.getUserByName(name)['id'], 1)
        with self.assertRaises(Exception):
            userMapper.getUserByName('admin')
        self.assertEqual(userMapper.getUserByName('other')['id'], 2)
        self.request_json('/svr/user', 'PUT', {'userName': 'admin'}, cookie=fresh)
        self.assertEqual(self.request_json('/svr/user', cookie=cookie)[1]['code'], 401)

    def test_racing_renames_have_one_winner(self):
        def rename(user_id):
            set_context_lang('en')
            try:
                userService.editUserName(user_id, 'contended')
                return True
            except Exception:
                return False
        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(sorted(executor.map(rename, [1, 2])), [False, True])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("select count(*) from user_list where userName='contended'").fetchone()[0], 1)

    def test_cookie_has_no_password_hash_honors_expiry_and_expires_on_password_change(self):
        response, _ = self.request_json('/svr/noAuth/login', 'POST', {'userName': 'admin', 'passwd': self.password})
        record = SimpleCookie(response.headers['Set-Cookie'])[cookieName]
        self.assertTrue(record['httponly'])
        self.assertEqual(record['samesite'], 'Lax')
        self.assertTrue(bool(record['expires']))
        payload = decode_signed_value(self.secret, cookieName, record.value)
        self.assertEqual(set(json.loads(payload)), {'id', 'userName', 'sv'})
        self.assertFalse(self.hash.encode() in payload)
        expired = create_signed_value(self.secret, cookieName, payload, clock=lambda: time.time() - 3 * 86400)
        self.assertEqual(self.request_json('/svr/user', cookie=cookieName + '=' + expired.decode())[1]['code'], 401)
        old_payload = json.dumps({'id': 1, 'userName': 'admin', 'passwd': self.hash})
        legacy = create_signed_value(self.secret, cookieName, old_payload).decode()
        self.assertEqual(self.request_json('/svr/user', cookie=cookieName + '=' + legacy)[1]['code'], 401)
        cookie = response.headers['Set-Cookie'].split(';', 1)[0]
        _, result = self.request_json('/svr/user', 'PUT', {'oldPasswd': self.password,
                                     'passwd': secrets.token_urlsafe(20)}, cookie=cookie)
        self.assertEqual(result['code'], 200)
        self.assertEqual(self.request_json('/svr/user', cookie=cookie)[1]['code'], 401)

    def test_failed_logins_use_socket_peer_not_forwarded_headers(self):
        for i in range(4):
            with self.assertLogs(level='ERROR'):
                _, result = self.request_json('/svr/noAuth/login', 'POST', {'userName': 'admin', 'passwd': ''},
                                              headers={'X-Forwarded-For': f'192.0.2.{i + 1}'})
            self.assertEqual(result['code'], 500)
        self.assertEqual(set(userService.ERR_PWD), {'127.0.0.1'})
        with self.assertLogs(level='ERROR'):
            _, blocked = self.request_json('/svr/noAuth/login', 'POST', {'userName': 'admin', 'passwd': self.password})
        self.assertEqual(blocked['code'], 500)
        sock = SimpleNamespace(getpeername=lambda: ('192.0.2.20', 2345))
        peer = SimpleNamespace(connection=SimpleNamespace(stream=SimpleNamespace(socket=sock)))
        self.assertEqual(userService.checkPwd(1, self.password, request=peer)['id'], 1)
