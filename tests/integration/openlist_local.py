"""Opt-in integration test. OPENLIST_TEST_BINARY must identify a trusted local OpenList executable."""
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from common import LNG, config, sqlInit
from mapper import jobMapper, openlistMapper
from service.engine import engineService
from service.openlist import openlistService
from service.syncJob import jobClient, taskService


@unittest.skipUnless(os.environ.get('OPENLIST_TEST_BINARY'), 'set OPENLIST_TEST_BINARY to run a disposable server')
class OpenListLocalTests(unittest.TestCase):
    def setUp(self):
        binary = str(Path(os.environ['OPENLIST_TEST_BINARY']).resolve(strict=True))
        tmp = tempfile.TemporaryDirectory(prefix='ols-integration-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        data = self.root / 'server'
        data.mkdir()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        (data / 'config.json').write_text(json.dumps({
            'scheme': {'address': '127.0.0.1', 'http_port': port, 'https_port': -1},
            'log': {'enable': False},
        }), encoding='utf8')
        command = [binary, '--data', str(data)]
        env = {'PATH': os.defpath, 'HOME': tmp.name, 'TMPDIR': tmp.name, 'NO_PROXY': '127.0.0.1',
               'OPENLIST_ADMIN_PASSWORD': secrets.token_urlsafe(32)}
        options = dict(cwd=tmp.name, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        server = subprocess.Popen(command + ['server'], **options)

        def stop():
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(8)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()

        self.addCleanup(stop)
        session = requests.Session()
        session.trust_env = False
        self.addCleanup(session.close)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and server.poll() is None:
            try:
                if session.get(self.url + '/ping', timeout=1).ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(.1)
        else:
            self.fail('isolated OpenList server did not start')

        def post(path, body):
            response = session.post(self.url + path, json=body, timeout=8)
            response.raise_for_status()
            payload = response.json()
            if payload.get('code') != 200:
                message = str(payload.get('message', 'unknown error')).replace(token, '<redacted>')
                self.fail(f'OpenList {path}: {payload.get("code")} {message[:180]}')
            return payload.get('data')

        # Only the freshly initialized test database, never a user's configuration or a shared instance.
        result = subprocess.run(command + ['admin', 'token'], timeout=15,
                                **dict(options, stdout=subprocess.PIPE), text=True)
        token = next((line.partition('Admin token:')[2].strip() for line in result.stdout.splitlines()
                      if line.startswith('Admin token:')), None)
        self.assertTrue(result.returncode == 0 and bool(token), 'could not initialize isolated storage client')
        session.headers['Authorization'] = token
        self.storage = self.root / 'mount'
        self.storage.mkdir()
        post('/api/admin/storage/create', {'mount_path': '/qa', 'driver': 'Local', 'cache_expiration': 0,
                                          'addition': json.dumps({'root_folder_path': str(self.storage),
                                                                  'show_hidden': True, 'thumbnail': False})})
        self.db = str(self.root / 'sync.db')
        cfg = {'db': {'dbname': self.db}, 'server': {'password': 'fixture', 'passwdStr': 'fixture',
                                                      'source_full_scan_days': 1, 'max_copy': 2}}
        for patcher in (mock.patch.object(config, 'sysConfig', cfg), mock.patch.object(LNG, 'sysLanguage', 'en'),
                        mock.patch.object(engineService, 'clientList', {}),
                        mock.patch.object(engineService, 'copyLimiters', {}),
                        mock.patch.object(taskService.refreshService, 'refresh_after_task')):
            patcher.start()
            self.addCleanup(patcher.stop)
        sqlInit.init_sql()
        engine = openlistMapper.addOpenlist(dict(remark='loopback', url=self.url, userName='admin', token=token))
        self.remote = openlistService.getClientById(engine)
        with sqlite3.connect(self.db) as conn:
            conn.execute("insert into job(id, enable, openlistId, srcPath, dstPath, method, isCron, sourceMode) "
                         "values(1,1,?,'/qa/src','/qa/dst',0,2,1)", (engine,))
        self.client = jobClient.JobClient(jobMapper.getJobById(1))

    def run_job(self):
        finished = threading.Event()
        release = self.client.finishRun

        def signal(task=None):
            release(task)
            finished.set()

        with mock.patch.object(self.client, 'finishRun', side_effect=signal):
            self.assertTrue(self.client.doJob())
            if not finished.wait(35):
                self.client.abortJob()
                finished.wait(8)
                self.fail('job timed out')
        with sqlite3.connect(self.db) as conn:
            status, counts = conn.execute('select status,taskNum from job_task order by id desc limit 1').fetchone()
        self.assertFalse(self.client.runLock.locked())
        return status, json.loads(counts)

    def test_paging_copy_incremental_and_full_repair(self):
        paged = self.storage / 'paged'
        paged.mkdir()
        names = {f'file-{i:03d}' for i in range(207)}
        for name in names:
            (paged / name).touch()
        self.assertEqual(names, set(self.remote.fileListApi('/qa/paged')))
        (self.storage / 'src').mkdir()
        (self.storage / 'dst').mkdir()
        source, target = self.storage / 'src/episode', self.storage / 'dst/episode'
        source.write_bytes(b'episode\x00payload')
        status, summary = self.run_job()
        self.assertEqual((2, 1), (status, summary['successNum']))
        self.assertEqual(source.read_bytes(), target.read_bytes())
        self.assertEqual(1, jobMapper.getSourceSnapshot(1)['meta']['initialized'])
        target.unlink()  # Only this fixture's copy under TemporaryDirectory.
        status, summary = self.run_job()
        self.assertEqual((2, 0), (status, summary['allNum']))
        self.assertFalse(target.exists())
        with sqlite3.connect(self.db) as conn:
            conn.execute('update job_source_snapshot_meta set fullScanTime=1 where jobId=1')
        status, summary = self.run_job()
        self.assertEqual((2, 1), (status, summary['successNum']))
        self.assertEqual(source.read_bytes(), target.read_bytes())


if __name__ == '__main__':
    unittest.main()
