"""Stage 4 protocol regression: deterministic peers, plus services bound only to loopback."""
import ftplib
import hashlib
import io
import ntpath
import os
import posixpath
import socketserver
import stat
import threading
import unittest
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from service.storage.drivers.base import RAPID_UPLOAD, TransferCancelled
from service.storage.drivers.ftp import FtpDriver
from service.storage.drivers.sftp import SftpDriver
from service.storage.drivers.smb import SmbDriver


class MemoryFtp:
    def __init__(self, payload):
        self.files = {'/source': payload}

    def mlsd(self, path):
        prefix = path.rstrip('/') + '/'
        return [(p[len(prefix):], {'type': 'file', 'size': str(len(v))})
                for p, v in self.files.items() if p.startswith(prefix) and '/' not in p[len(prefix):]]

    def close(self):
        pass

    def voidcmd(self, command):
        assert command == 'TYPE I'

    def size(self, path):
        return len(self.files[path])

    def retrbinary(self, command, callback, blocksize):
        data = self.files[command[5:]]
        for start in range(0, len(data), 733):
            callback(data[start:start + 733])

    def storbinary(self, command, source, blocksize, callback):
        chunks = []
        try:
            while chunk := source.read(997):
                chunks.append(chunk)
                callback(chunk)
        finally:
            # A real peer may retain partial STOR data when the client cancels.
            self.files[command[5:]] = b''.join(chunks)

    def rename(self, source, destination):
        self.files[destination] = self.files.pop(source)

    def delete(self, path):
        self.files.pop(path, None)


class MemorySmb:
    def __init__(self):
        self.files = {}
        self.path = SimpleNamespace(exists=lambda path, **kw: path in self.files)

    def register_session(self, server, **kw):
        connection = SimpleNamespace(sequence_lock=threading.Lock(), sequence_window={'low': 0, 'high': 64})
        return SimpleNamespace(connection=connection)

    def scandir(self, path, **kw):
        return (SimpleNamespace(name=ntpath.basename(p), is_dir=lambda **kw: False)
                for p in self.files if ntpath.dirname(p).rstrip('\\') == path.rstrip('\\'))

    def stat(self, path, **kw):
        if path not in self.files:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_mode=stat.S_IFREG, st_size=len(self.files[path]))

    def makedirs(self, path, **kw):
        pass

    @contextmanager
    def open_file(self, path, mode, **kw):
        if mode == 'rb':
            with io.BytesIO(self.files[path]) as source:
                yield source
        else:
            assert mode == 'xb'
            if path in self.files:
                raise FileExistsError(path)
            with io.BytesIO() as target:
                try:
                    yield target
                finally:
                    self.files[path] = target.getvalue()

    def replace(self, source, destination, **kw):
        self.files[destination] = self.files.pop(source)

    def rename(self, source, destination, **kw):
        if destination in self.files:
            raise FileExistsError(destination)
        self.replace(source, destination, **kw)

    def remove(self, path, **kw):
        del self.files[path]


class ProtocolMockRegressionTests(unittest.TestCase):
    def test_ftp_listing_and_stream_roundtrip_preserve_exact_bytes(self):
        payload = hashlib.shake_256(b'ftp fixture').digest(131071)
        peer = MemoryFtp(payload)
        driver = FtpDriver({'host': 'controlled-fixture.invalid', 'root_path': '/'})
        with patch.object(driver, '_connect', lambda: nullcontext(peer)):
            entries = driver.list('/')
            self.assertEqual(entries, [{'name': 'source', 'is_dir': False, 'size': len(payload)}])
            restored = io.BytesIO()
            driver.download('/source', restored)
            self.assertEqual(restored.getvalue(), payload)
            driver.upload('/destination', io.BytesIO(payload), len(payload))
            self.assertEqual(peer.files, {'/destination': payload, '/source': payload})

    def test_ftp_cancel_keeps_existing_destination_and_discards_temporary(self):
        peer = MemoryFtp(b'source')
        peer.files['/destination'] = b'old'
        before = peer.files.copy()
        driver = FtpDriver({'host': 'controlled-fixture.invalid'})
        with patch.object(driver, '_connect', lambda: nullcontext(peer)):
            for already_cancelled in (True, False):
                with self.subTest(already_cancelled=already_cancelled):
                    cancel = threading.Event()
                    if already_cancelled:
                        cancel.set()
                    payload = b'new' * 1000
                    with self.assertRaises(TransferCancelled):
                        driver.upload('/destination', io.BytesIO(payload), len(payload),
                                      progress=lambda _: cancel.set(), cancel=cancel)
                    self.assertEqual(peer.files, before)

    def test_ftp_failed_publish_restores_existing_destination(self):
        peer = MemoryFtp(b'source')
        peer.files['/destination'] = b'old'
        before = peer.files.copy()
        rename = peer.rename

        def reject_new_file(source, destination):
            if destination == '/destination' and peer.files[source] == b'new':
                raise ftplib.error_perm('550 publish refused')
            rename(source, destination)

        driver = FtpDriver({'host': 'controlled-fixture.invalid'})
        with patch.object(driver, '_connect', lambda: nullcontext(peer)), patch.object(peer, 'rename', reject_new_file):
            with self.assertRaises(ftplib.error_perm):
                driver.upload('/destination', io.BytesIO(b'new'), 3)
        self.assertEqual(peer.files, before)

    def test_smb_list_transfer_and_cancel_contract_against_memory_peer(self):
        payload = hashlib.shake_256(b'smb fixture').digest(65539)
        peer = MemorySmb()
        destination = r'\\controlled-fixture.invalid\share\destination'
        with patch.dict('sys.modules', {'smbclient': peer}):
            driver = SmbDriver({'host': 'controlled-fixture.invalid', 'share': 'share'})
            self.addCleanup(driver.close)
            self.assertEqual(driver.list('/'), [])
            driver.upload('/destination', io.BytesIO(payload), len(payload))
            self.assertEqual(peer.files, {destination: payload})
            self.assertEqual(driver.list('/'), [{'name': 'destination', 'is_dir': False, 'size': len(payload)}])
            restored = io.BytesIO()
            driver.download('/destination', restored)
            self.assertEqual(restored.getvalue(), payload)
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(TransferCancelled):
                driver.upload('/destination', io.BytesIO(b'new'), 3, cancel=cancel)
            self.assertEqual(peer.files, {destination: payload})
            with self.assertRaises(OSError):
                driver.upload('/destination', io.BytesIO(b'partial'), 20)
            self.assertEqual(peer.files, {destination: payload})


@contextmanager
def serving(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def part_endpoint(statuses):
    attempts = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            attempts.append((self.path, body))
            self.send_response(statuses[min(len(attempts), len(statuses)) - 1])
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    with serving(server):
        yield 'http://127.0.0.1:{}/part'.format(server.server_port), attempts


class AliyunRegressionTests(unittest.TestCase):
    def setUp(self):
        try:
            import requests
            from cryptography.hazmat.primitives.ciphers.aead import AESSIV
        except ImportError as exc:
            self.skipTest('Aliyun driver dependencies unavailable: {}'.format(exc))
        from service.storage.drivers.aliyun import AliyunDriveDriver
        self.driver = AliyunDriveDriver({'client_id': 'fixture', 'client_secret': 'fixture',
                                        'refresh_token': 'fixture', 'drive_id': 'fixture-drive'})
        self.driver.session.trust_env = False  # Never consult user proxies or netrc, even for loopback.
        self.addCleanup(self.driver.session.close)
        self.driver._find_named = Mock(return_value=[])

    @staticmethod
    def new_part(url):
        return {'file_id': 'fixture', 'upload_id': 'fixture-upload',
                'part_info_list': [{'part_number': 1, 'upload_url': url}]}

    def test_aliyun_real_local_put_retries_part_without_corrupting_bytes(self):
        payload = hashlib.shake_256(b'aliyun local part retry').digest(131071)
        progress = []
        with part_endpoint([503, 200]) as (url, attempts), patch('service.storage.drivers.aliyun.time.sleep'):
            self.driver._request = Mock(side_effect=[self.new_part(url), {'file_id': 'fixture'}])
            self.driver.upload('/fixture', io.BytesIO(payload), len(payload), progress.append)
        self.assertEqual(attempts, [('/part', payload), ('/part', payload)])
        self.assertEqual(progress, [0.99, 1.0])

    def test_aliyun_exhausted_put_retries_abort_only_the_new_file(self):
        payload = b'incomplete replacement'
        self.driver._find_named.return_value = [{'name': 'fixture', 'type': 'file', 'file_id': 'old'}]
        progress = []
        with part_endpoint([503]) as (url, attempts), patch('service.storage.drivers.aliyun.time.sleep'):
            self.driver._request = Mock(side_effect=[self.new_part(url), {}])
            with self.assertRaisesRegex(RuntimeError, 'part upload failed after retries'):
                self.driver.upload('/fixture', io.BytesIO(payload), len(payload), progress.append)
        self.assertEqual(attempts, [('/part', payload)] * 3)
        self.assertNotIn(1.0, progress)
        calls = self.driver._request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['/adrive/v1.0/openFile/create', '/adrive/v1.0/openFile/delete'])
        self.assertEqual(calls[-1].args[1], {'drive_id': 'fixture-drive', 'file_id': 'fixture'})

    def test_aliyun_rapid_upload_is_mocked_cloud_hit_with_no_network_part(self):
        from service.storage.drivers.aliyun import AliyunAPIError
        self.driver.RAPID_UPLOAD_THRESHOLD = 100
        payload = b'x' * 1024
        self.driver._request = Mock(side_effect=[
            AliyunAPIError('pre-hash exists', 'PreHashMatched'),
            {'file_id': 'fixture', 'rapid_upload': True},
        ])
        self.driver.session.put = Mock(side_effect=AssertionError('rapid path must not PUT bytes'))
        result = self.driver.upload('/fixture', io.BytesIO(payload), len(payload))
        self.assertEqual(result, RAPID_UPLOAD)
        self.driver.session.put.assert_not_called()
        self.assertEqual(self.driver._request.call_count, 2)


@contextmanager
def sftp_loopback():
    """A real SSH/SFTP endpoint with a flat, in-memory /srv and a one-run host key."""
    try:
        import paramiko
    except ImportError as exc:
        raise unittest.SkipTest('SFTP driver dependency unavailable: {}'.format(exc)) from exc
    files = {}
    key = paramiko.ECDSAKey.generate()

    class Auth(paramiko.ServerInterface):
        def check_auth_password(self, username, password):
            return (paramiko.AUTH_SUCCESSFUL if (username, password) == ('stage4', 'fixture')
                    else paramiko.AUTH_FAILED)

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    class Files(paramiko.SFTPServerInterface):
        def lstat(self, path):
            value = paramiko.SFTPAttributes()
            value.filename = posixpath.basename(path)
            if path in ('/', '/srv'):
                value.st_mode, value.st_size = stat.S_IFDIR, 0
            elif path in files:
                value.st_mode, value.st_size = stat.S_IFREG, len(files[path])
            else:
                return paramiko.SFTP_NO_SUCH_FILE
            return value

        def list_folder(self, path):
            if path != '/srv':
                return paramiko.SFTP_NO_SUCH_FILE
            return [self.lstat(p) for p in files if posixpath.dirname(p) == path]

        def open(self, path, flags, attr):
            if flags & os.O_WRONLY:
                if path in files and flags & os.O_EXCL:
                    return paramiko.SFTP_FAILURE

                class Writer(paramiko.SFTPHandle):
                    def close(self):
                        files[path] = self.writefile.getvalue()
                        super().close()

                handle = Writer(flags)
                handle.writefile = io.BytesIO()
            elif path in files:
                handle = paramiko.SFTPHandle(flags)
                handle.readfile = io.BytesIO(files[path])
            else:
                return paramiko.SFTP_NO_SUCH_FILE
            return handle

        def posix_rename(self, oldpath, newpath):
            if oldpath not in files:
                return paramiko.SFTP_NO_SUCH_FILE
            files[newpath] = files.pop(oldpath)
            return paramiko.SFTP_OK

        def remove(self, path):
            if path not in files:
                return paramiko.SFTP_NO_SUCH_FILE
            del files[path]
            return paramiko.SFTP_OK

    class Peer(socketserver.BaseRequestHandler):
        def handle(self):
            transport = paramiko.Transport(self.request)
            try:
                transport.add_server_key(key)
                transport.set_subsystem_handler('sftp', paramiko.SFTPServer, Files)
                transport.start_server(server=Auth())
                channel = transport.accept(timeout=8)
                if channel:
                    transport.join(timeout=12)
            except (EOFError, ConnectionResetError):
                # The client deliberately disconnects when the fixture key does not match.
                pass
            finally:
                transport.close()

    server = socketserver.TCPServer(('127.0.0.1', 0), Peer)
    with serving(server):
        driver = SftpDriver({'host': '127.0.0.1', 'port': server.server_address[1], 'username': 'stage4',
                             'password': 'fixture', 'timeout': 8, 'root_path': '/srv',
                             'host_key_fingerprint': key.fingerprint})
        yield driver, files


class SftpLoopbackRegressionTests(unittest.TestCase):
    def test_real_loopback_listing_download_upload_and_exact_bytes(self):
        payload = hashlib.shake_256(b'sftp packets').digest(65539)
        with sftp_loopback() as (driver, files):
            files['/srv/source'] = payload
            entries = driver.list('/')
            self.assertEqual([(e['name'], e['is_dir'], e['size']) for e in entries], [('source', False, len(payload))])
            restored = io.BytesIO()
            driver.download('/source', restored)
            self.assertEqual(restored.getvalue(), payload)
            driver.upload('/destination', io.BytesIO(payload), len(payload))
            self.assertEqual(files, {'/srv/source': payload, '/srv/destination': payload})

    def test_real_loopback_short_upload_preserves_old_file_and_removes_partial(self):
        with sftp_loopback() as (driver, files):
            files['/srv/destination'] = b'old'
            with self.assertRaisesRegex(OSError, 'expected file size'):
                driver.upload('/destination', io.BytesIO(b'partial'), 20)
            self.assertEqual(files, {'/srv/destination': b'old'})

    def test_real_loopback_rejects_wrong_host_key_before_any_transfer(self):
        with sftp_loopback() as (driver, files):
            driver.host_key_fingerprint = 'SHA256:' + 'A' * 43
            with self.assertRaisesRegex(ValueError, 'does not match'):
                driver.list('/')
            self.assertEqual(files, {})


if __name__ == '__main__':
    unittest.main()
