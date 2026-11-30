"""Folder pickers: synthetic peers, no filesystem mounts or cloud account."""
import base64
import json
import stat
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from tornado.testing import AsyncHTTPTestCase
from tornado.web import Application

from controller.storageController import Storage
from service.storage import storageService as storage
from service.storage.drivers.ftp import FtpDriver
from service.storage.drivers.sftp import SftpDriver
from service.storage.drivers.smb import SmbDriver
from service.storage.drivers.local import LocalDriver


class PickerTests(unittest.TestCase):
    def mock(self, obj, attr, **kwargs):
        p = patch.object(obj, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        self.mock(storage, '_requireTaoSync')
        self.cached = self.mock(storage.engineService, 'getClientById').return_value
        self.pin = 'SHA256:' + base64.b64encode(bytes(range(32))).decode().rstrip('=')
        self.ftp = dict(engineId=1, path='/p', driverType='ftp', config={'host': 'peer.invalid', 'root_path': '/base'})
        self.ali = dict(engineId=1, parentId='root', name='new', config={'client_id': 'app', 'client_secret': 's',
                                                                       'refresh_token': 'r'})

    def test_ftp_scope_directory_filter_and_single_leaf_creation(self):
        ftp = Mock()
        listings = {'/': [('base', {'type': 'dir'})], '/base': [('p', {'type': 'dir'}), ('link', {'type': 'link'})],
                    '/base/p': [('d', {'type': 'dir'}), ('f', {'type': 'file'}), ('link', {'type': 'OS.unix=slink'})]}
        ftp.mlsd.side_effect = lambda path: listings[path]
        conn = MagicMock()
        conn.__enter__.return_value = ftp
        self.mock(FtpDriver, '_connect', return_value=conn)
        self.assertEqual({'directories': [{'name': 'd', 'path': '/p/d'}]}, storage.remoteFolder(self.ftp))
        self.assertEqual({'directory': {'name': 'new', 'path': '/p/new'}},
                         storage.remoteFolder(dict(self.ftp, name='new'), create=True))
        for name in ('d', 'f', 'link'):
            with self.subTest(name=name), self.assertRaises(FileExistsError):
                storage.remoteFolder(dict(self.ftp, name=name), create=True)
        with self.assertRaises(ValueError):
            storage.remoteFolder(dict(self.ftp, path='/link/below', name='new'), create=True)
        ftp.mkd.assert_called_once_with('/base/p/new')
        self.cached._listingChange.assert_called_once_with({'driverType': 'ftp', 'config': self.ftp['config']},
                                                           '/p/new', 'directory')
        self.assertEqual(6, conn.__exit__.call_count)

    def test_sftp_scope_pin_nonrecursive_create_and_no_overwrite(self):
        cfg = {'root_path': '/base', 'host': 'peer.invalid', 'username': 'test', 'password': 'synthetic',
               'host_key_fingerprint': self.pin}
        req = dict(self.ftp, driverType='sftp', config=cfg)
        peer = Mock()
        peer.normalize.side_effect = lambda path: path
        peer.lstat.side_effect = lambda p: SimpleNamespace(st_mode=stat.S_IFLNK if p == '/base/link' else stat.S_IFDIR)
        peer.listdir_attr.return_value = [SimpleNamespace(filename=name, st_mode=mode) for name, mode in
                                          [('child', stat.S_IFDIR), ('link', stat.S_IFLNK), ('file', stat.S_IFREG)]]
        connect = self.mock(SftpDriver, '_connect', return_value=nullcontext(peer))
        with self.assertRaises(ValueError):
            storage.remoteFolder(dict(req, config=dict(cfg, host_key_fingerprint='')))
        connect.assert_not_called()
        self.assertEqual({'directories': [{'name': 'child', 'path': '/p/child'}]}, storage.remoteFolder(req))
        with self.assertRaises(ValueError):
            storage.remoteFolder(dict(req, path='/link', name='new'), create=True)
        peer.mkdir.assert_not_called()
        create = dict(req, name='new')
        self.assertEqual({'directory': {'name': 'new', 'path': '/p/new'}}, storage.remoteFolder(create, create=True))
        peer.mkdir.assert_called_once_with('/base/p/new')
        peer.mkdir.side_effect = FileExistsError('sensitive peer detail')
        with self.assertRaisesRegex(FileExistsError, '^directory name already exists$'):
            storage.remoteFolder(create, create=True)
        self.cached._listingChange.assert_called_once()

    def test_hidden_smb_share_direct_access_no_ipc_no_reparse(self):
        cfg = dict(host='host.invalid', share='Backup$', root_path='/base')
        req = dict(self.ftp, driverType='smb', config=cfg)
        self.mock(storage.discoveryService, 'list_smb_shares', side_effect=AssertionError('unexpected enumeration'))
        reader = self.mock(SmbDriver, 'list_filtered', return_value=[{'name': 'child', 'is_dir': True}])
        # Capture only the driver's explicit close (not its destructor).
        self.mock(SmbDriver, '__del__', return_value=None)
        close = self.mock(SmbDriver, 'close')
        self.assertEqual({'directories': [{'name': 'child', 'path': '/p/child'}]}, storage.remoteFolder(req))
        self.assertEqual('/base/p', reader.call_args.args[0])
        peer = self.mock(SmbDriver, '_client').return_value
        peer.stat.return_value = SimpleNamespace(st_file_attributes=0)
        storage.remoteFolder(dict(req, name='new'), create=True)
        self.assertEqual(r'\\host.invalid\Backup$\base\p\new', peer.mkdir.call_args.args[0])
        peer.stat.return_value = SimpleNamespace(st_file_attributes=0x400)
        with self.assertRaises(ValueError):
            storage.remoteFolder(dict(req, name='other'), create=True)
        self.assertEqual(1, peer.mkdir.call_count)
        self.assertEqual(3, close.call_count)
        self.cached._listingChange.assert_called_once_with({'driverType': 'smb', 'config': cfg}, '/p/new', 'directory')
        for share in ('IPC$', ' ipC$', '/IPC$/', '\\IPC$\\', 'IPC$.'):
            with self.subTest(share=share), self.assertRaises(ValueError):
                storage.remoteFolder(dict(req, config=dict(cfg, share=share)))
        reader.assert_called_once()

    def test_reject_wrong_types_and_noncanonical_paths_before_connect(self):
        factory = self.mock(storage, 'createDriver')
        for extra in [{'path': path} for path in ('relative', '/p//q', '/../p', '/p/.', '/p/', '/p\\q', '/\x7f', 2)] + [
                {'name': name} for name in ('', 1, '.', '..', 'a/b', 'a\\b', 'a\n')] + [
                {'config': []}, {'config': {'root_path': ['/p']}}, {'config': {'host': 42}}, {'config': {'tls': 'false'}},
                {'mountId': False}, {'engineId': True},
                {'driverType': 'crypt'}]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                storage.remoteFolder(dict(self.ftp, **extra), create='name' in extra)
        mount = self.mock(storage.storageMapper, 'getMountById')
        for engine, kind in ((2, 'ftp'), (1, 'smb')):
            mount.return_value = {'engineId': engine, 'driverType': kind, 'config': {}}
            with self.assertRaises(ValueError):
                storage.remoteFolder(dict(self.ftp, mountId=7, name='new'), create=True)
        for extra in ({'parentId': []}, {'parentId': None}, {'name': 'a/b'}, {'driverType': 'ftp'}, {'config': []}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                storage.browseAliyun(dict(self.ali, **extra), create=True)
        factory.assert_not_called()

    def test_masked_password_bound_to_actual_login_transport_and_pin(self):
        orig = dict(host='host.invalid', username='test', password='synthetic', tls=True)
        mount = self.mock(storage.storageMapper, 'getMountById', return_value={'engineId': 1, 'driverType': 'ftp',
                                                                              'config': orig})
        for overrides, keep in (({}, True), ({'username': 'test '}, False), ({'username': ' test'}, False),
                                ({'host': 'other.invalid'}, False), ({'port': 22}, False), ({'tls': False}, False)):
            req = dict(self.ftp, mountId=7, config=dict(overrides, password=''))
            self.assertEqual(keep, bool(storage._networkRequestConfig(req, 'ftp')['password']))
        mount.return_value = dict(engineId=1, driverType='sftp', config=dict(orig, host_key_fingerprint=self.pin))
        with self.assertRaises(ValueError):
            storage.remoteFolder(dict(self.ftp, driverType='sftp', mountId=7, config={'host_key_fingerprint': ''}))

    def test_provider_exceptions_are_redacted_on_error_and_close(self):
        marker = 'https://test:secret@peer.invalid/file?signature=synthetic'
        driver = self.mock(storage, 'createDriver').return_value
        driver.list_filtered.side_effect = RuntimeError(marker)
        with self.assertRaisesRegex(ValueError, '^remote folder operation failed$') as ctx:
            storage.remoteFolder(dict(self.ftp, driverType='smb', config={'share': 'Backup$'}))
        self.assertTrue(ctx.exception.__suppress_context__)
        driver.close.assert_called_once()
        driver.session.close.side_effect = RuntimeError(marker)
        with self.assertRaisesRegex(ValueError, '^Aliyun folder operation failed$'):
            storage.browseAliyun(self.ali)

    def test_aliyun_folder_creation_grant_binding_and_cache(self):
        driver = self.mock(storage, 'createDriver').return_value
        driver.create_folder.return_value = {'file_id': 'child'}
        driver.cache_scope.return_value = 'selected-drive'
        driver._list_id.return_value = [{'type': 'folder', 'file_id': 'child', 'file_name': 'new'}, {'type': 'file'}]
        driver.access_token, driver.refresh_token, driver.refresh_proof, driver.expires_at = 'access', 'refresh', '', 42
        cache = Mock()
        # The implementation is shared with another slice; this test uses only its contract.
        with patch('common.directoryCache.storedListings', cache):
            new = storage.browseAliyun(self.ali, create=True)
            self.assertEqual({'directory': {'id': 'child', 'name': 'new'}, 'authorization': {
                'access_token': 'access', 'refresh_token': 'refresh', 'refresh_proof': '', 'expires_at': 42}}, new)
            driver.create_folder.assert_called_with('root', 'new')
            driver._ensure_drive.assert_called_with(strict=True)
            cache.cloudMkdir.assert_called_once_with('selected-drive', 'root', 'new')
            orig = dict(self.ali['config'], auth_mode='direct', access_token='saved', drive_id='saved-drive')
            self.mock(storage.storageMapper, 'getMountById', return_value={'id': 7, 'engineId': 1,
                      'driverType': 'aliyun', 'authVersion': 3, 'config': orig})
            req = dict(self.ali, mountId=7, config={'refresh_token': '', 'client_secret': '', 'drive_type': 'backup'})
            self.assertEqual({'directories': [{'id': 'child', 'name': 'new'}]}, storage.browseAliyun(req))
            self.assertEqual({'directory': {'id': 'child', 'name': 'new'}}, storage.browseAliyun(req, create=True))
            config = storage.createDriver.call_args.args[1]
            self.assertNotIn('drive_id', config)
            self.assertEqual('root', config['root_folder_id'])
            self.assertEqual(3, storage.createDriver.call_args.kwargs['auth_version'])
            with self.assertRaises(ValueError):
                storage.browseAliyun(dict(req, config={'client_secret': 'different'}), create=True)
            driver.create_folder.return_value = {'exist': True}
            with self.assertRaises(FileExistsError):
                storage.browseAliyun(req, create=True)
            self.assertEqual(2, cache.cloudMkdir.call_count)
            self.assertEqual(4, driver.session.close.call_count)

    def test_crypt_backing_uses_mount_identity_and_only_creates_existing_parent_leaf(self):
        with tempfile.TemporaryDirectory() as root:
            import os
            os.makedirs(os.path.join(root, "nested"))
            physical = LocalDriver({"root_path": root})
            target = {"id": 7, "engineId": 1, "name": "physical", "driverType": "local", "enabled": 1,
                      "configVersion": 4, "config": {"root_path": root}}
            client = SimpleNamespace(mounts_by_id={7: target}, getDriver=lambda mount: physical,
                                     _listingChange=Mock())
            self.mock(storage, "_requireTaoSync")
            self.mock(storage.engineService, "engineLock", return_value=nullcontext())
            self.mock(storage.engineService, "requireNotQuarantined")
            self.mock(storage.engineService, "requireIdle")
            self.mock(storage.storageMapper, "getMountById", return_value=target)
            self.mock(storage.engineService, "getClientById", return_value=client)
            request = {"engineId": 1, "mountId": 7, "configVersion": 4, "path": "/nested"}
            self.assertEqual({"directories": []}, storage.backingFolder(request))
            result = storage.backingFolder(dict(request, name="created"), create=True)
            self.assertEqual({"directory": {"name": "created", "path": "/nested/created"}}, result)
            self.assertTrue(os.path.isdir(os.path.join(root, "nested", "created")))
            client._listingChange.assert_called_once_with(target, "/nested/created", "directory")
            with self.assertRaises(FileExistsError):
                storage.backingFolder(dict(request, name="created"), create=True)
            with self.assertRaises(FileNotFoundError):
                storage.backingFolder(dict(request, path="/missing", name="not-created"), create=True)
            self.assertFalse(os.path.exists(os.path.join(root, "missing")))

            storage.storageMapper.getMountById.return_value = dict(target, configVersion=5)
            with self.assertRaisesRegex(ValueError, "reload"):
                storage.backingFolder(dict(request, path="/nested", name="stale"), create=True)
            self.assertFalse(os.path.exists(os.path.join(root, "nested", "stale")))
            storage.storageMapper.getMountById.return_value = target
            client.mounts_by_id[7] = dict(target, name="renamed")
            with self.assertRaisesRegex(ValueError, "reload"):
                storage.backingFolder(dict(request, path="/nested", name="moved"), create=True)
            self.assertFalse(os.path.exists(os.path.join(root, "nested", "moved")))
            self.assertEqual(1, client._listingChange.call_count)

    def test_cloud_backing_uses_configured_subfolder_not_drive_root(self):
        driver = Mock(root_folder_id='mounted-folder')
        driver._list_id.return_value = [dict(name='sub', type='folder', file_id='mounted-child')]
        driver.create_folder.return_value = {'file_id': 'created'}
        storage._createBackingLeaf(driver, 'aliyun', '/sub', 'new')
        driver._list_id.assert_called_once_with('mounted-folder')
        driver.create_folder.assert_called_once_with('mounted-child', 'new')


class PickerRoutes(AsyncHTTPTestCase):
    def get_app(self):
        return Application([('/svr/storage', Storage)])

    def test_post_routes_keep_execution_keys_out_and_do_not_cache(self):
        with patch('controller.baseController.apiKey.resolveUser', return_value={'id': 1, 'userName': 'test'}), \
             patch.object(storage, 'remoteFolder', return_value={'directories': []}) as remote, \
             patch.object(storage, 'browseAliyun', return_value={'directories': []}) as cloud, \
             patch.object(storage, 'backingFolder', return_value={'directories': []}) as backing:
            for action, handler in [('remoteBrowse', remote), ('remoteMkdir', remote),
                                    ('aliyunBrowse', cloud), ('aliyunMkdir', cloud)]:
                response = self.fetch('/svr/storage', method='POST', body=json.dumps({'action': action}),
                                      headers={'Authorization': 'general-fixture'})
                self.assertEqual(200, json.loads(response.body)['code'])
                self.assertEqual('no-store', response.headers['Cache-Control'])
                self.assertEqual(action.endswith('Mkdir'), handler.call_args.kwargs['create'])
            for action in ('backingBrowse', 'backingMkdir'):
                response = self.fetch('/svr/storage', method='POST', body=json.dumps({'action': action}),
                                      headers={'Authorization': 'general-fixture'})
                self.assertEqual(200, json.loads(response.body)['code'])
                self.assertEqual(action.endswith('Mkdir'), backing.call_args.kwargs['create'])
            denied = self.fetch('/svr/storage', method='POST', body=json.dumps({'action': 'remoteMkdir'}),
                                headers={'Authorization': 'tx-execution-fixture'})
            self.assertEqual(401, denied.code)
            self.assertEqual(2, remote.call_count)
            self.assertEqual(2, backing.call_count)
