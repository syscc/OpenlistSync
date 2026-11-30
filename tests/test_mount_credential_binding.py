"""Credential binding on mount edits and probes (private database, no network)."""
import base64
import secrets
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common import config, sqlInit
from mapper import storageMapper
from service.engine import engineService
from service.storage import storageService


class CredentialBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / 'test.sqlite')
        self.secret = secrets.token_urlsafe(24)
        settings = {'server': {'password': secrets.token_hex(12), 'passwdStr': secrets.token_hex(32),
                               'aliyun_auth_server': 'https://first.invalid'}, 'db': {'dbname': self.db}}
        for obj, name, value in [(config, 'sysConfig', settings), (engineService, 'clientList', {}),
                                 (engineService, 'copyLimiters', {}), (engineService, 'activeRuns', {})]:
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        sqlInit.init_sql()
        with sqlite3.connect(self.db) as db:
            self.engine = db.execute("select id from list where systemKey='builtin'").fetchone()[0]

    def add(self, kind, fields):
        if kind not in storageService.getSupportedDrivers():
            self.skipTest(f'{kind} extras not installed')
        return storageService.addMount({'name': kind, 'driverType': kind, 'engineId': self.engine, 'config': fields})

    def test_ftp_change_of_transport_requires_fresh_password(self):
        mid = self.add('ftp', {'host': 'ftp.invalid', 'username': 'test', 'tls': True, 'password': self.secret})
        with self.assertRaises(ValueError):
            storageService.updateMount({'id': mid, 'config': {'tls': False, 'password': ''}})
        row = storageMapper.getMountById(mid)
        self.assertEqual(1, row['configVersion'])
        self.assertTrue(row['config']['tls'])
        storageService.updateMount({'id': mid, 'config': {'passive': False, 'password': ''}})
        self.assertTrue(storageMapper.getMountById(mid)['config']['password'] == self.secret)
        replacement = secrets.token_urlsafe(24)
        storageService.updateMount({'id': mid, 'config': {'tls': False, 'password': replacement}})
        self.assertTrue(storageMapper.getMountById(mid)['config']['password'] == replacement)

    def check_sftp_binding(self, auth):
        pin = 'SHA256:' + base64.b64encode(bytes(range(32))).decode().rstrip('=')
        different = 'SHA256:' + base64.b64encode(bytes(reversed(range(32)))).decode().rstrip('=')
        fields = {'host': 'ssh.invalid', 'username': 'test', 'auth_type': auth, 'host_key_fingerprint': pin,
                  auth: self.secret}
        if auth == 'private_key':
            fields['private_key_passphrase'] = secrets.token_urlsafe(18)
        mid = self.add('sftp', fields)
        with patch.object(storageService, 'createDriver') as factory:
            for rejected in ('', different):
                for action in [storageService.updateMount, storageService.testSftp, storageService.browseSftp]:
                    with self.subTest(auth=auth, pin=rejected, action=action.__name__), self.assertRaises(ValueError):
                        action({'id': mid, 'engineId': self.engine, 'mountId': mid, 'path': '/',
                                'config': {'host_key_fingerprint': rejected, auth: ''}})
            factory.assert_not_called()
        self.assertEqual(1, storageMapper.getMountById(mid)['configVersion'])
        storageService.updateMount({'id': mid, 'config': {'timeout': 20, auth: ''}})
        self.assertTrue(storageMapper.getMountById(mid)['config'][auth] == self.secret)
        replacement = secrets.token_urlsafe(24)
        storageService.updateMount({'id': mid, 'config': {'host_key_fingerprint': different, auth: replacement}})
        stored = storageMapper.getMountById(mid)['config']
        self.assertTrue(stored[auth] == replacement)
        if auth == 'private_key':
            self.assertEqual('', stored['private_key_passphrase'])

    def test_sftp_password_is_bound_to_verified_identity(self):
        self.check_sftp_binding('password')

    def test_sftp_private_key_and_passphrase_are_bound_to_verified_identity(self):
        self.check_sftp_binding('private_key')

    def test_changed_authorization_service_cannot_reuse_old_cloud_grant(self):
        old = {'auth_mode': 'service', 'auth_service_url': 'https://first.invalid', 'refresh_token': self.secret,
               'refresh_proof': secrets.token_urlsafe(20), 'access_token': secrets.token_urlsafe(20)}
        mid = self.add('aliyun', old)
        config.getConfig()['server']['aliyun_auth_server'] = 'https://second.invalid'
        for url in ['', 'https://second.invalid']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                storageService.updateMount({'id': mid, 'config': {'auth_service_url': url, 'refresh_token': ''}})
        self.assertEqual(1, storageMapper.getMountById(mid)['configVersion'])
        renewed = {'auth_service_url': 'https://second.invalid', 'refresh_token': secrets.token_urlsafe(24),
                   'refresh_proof': secrets.token_urlsafe(24)}
        storageService.updateMount({'id': mid, 'config': renewed})
        stored = storageMapper.getMountById(mid)['config']
        self.assertTrue(stored['refresh_token'] == renewed['refresh_token'])
        self.assertNotEqual(old['access_token'], stored.get('access_token'))
