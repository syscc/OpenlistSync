"""A real add-only job against a simulated Aliyun source and a temporary local target."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from common import config, sqlInit
from mapper import jobMapper
from service.engine import engineService
from service.storage import storageService
from service.syncJob import jobClient


class RecursiveAliyunJobTests(unittest.TestCase):
    def test_new_sync_reads_replacement_tree_not_old_listed_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            database, target = root / 'job.db', root / 'target'
            target.mkdir()
            settings = {'db': {'dbname': str(database)}, 'server': {'password': 'fixture', 'passwdStr': 'fixture'}}
            with patch.object(config, 'sysConfig', settings), patch.multiple(
                    engineService, clientList={}, engineLocks={}, copyLimiters={}, activeRuns={}):
                sqlInit.init_sql()
                with sqlite3.connect(database) as db:
                    engine, = db.execute("select id from list where systemKey='builtin'").fetchone()
                    job = db.execute('insert into job(openlistId,srcPath,dstPath,method,sourceMode,isCron,'
                                     "useCacheS,useCacheT,scanIntervalS,scanIntervalT) values(?,'/source/','/target/',0,0,2,0,0,0,0)",
                                     (engine,)).lastrowid
                storageService.addMount(dict(engineId=engine, name='target', driverType='local',
                                             config={'root_path': str(target)}))
                source = storageService.addMount(dict(engineId=engine, name='source', driverType='aliyun', config={
                    'client_id': 'fixture', 'client_secret': 'fixture', 'refresh_token': 'fixture',
                    'drive_id': 'drive', 'root_folder_id': 'mounted-root'}))
                client = engineService.getClientById(engine)
                driver = client.getDriver(client.mounts_by_id[source])
                self.addCleanup(driver.session.close)

                def folder(name, fid):
                    return dict(type='folder', name=name, file_id=fid)


                data = b'contents of replacement'
                rows = {'mounted-root': [folder('branch', 'old')],
                        'old': [folder('obsolete', 'old-sub')],
                        'old-sub': [dict(type='file', name='ghost.txt', file_id='ghost', size=5)],
                        'new': [folder('nested', 'new-sub')],
                        'new-sub': [dict(type='file', name='real.txt', file_id='real', size=len(data))]}


                def find_named(parent, name):
                    return [item for item in rows.get(parent, []) if item.get('name') == name]

                def list_id(parent):
                    result = rows[parent]
                    if parent == 'mounted-root':
                        # The old directory moves outside the mount immediately after the first root listing.
                        rows[parent] = [folder('branch', 'new')]
                    return result
                driver._find_named = find_named

                def request(endpoint, body):
                    self.assertTrue(endpoint.endswith('/getDownloadUrl'))
                    self.assertEqual(body['file_id'], 'real')
                    return {'url': 'https://fixture.invalid/download'}

                response = Mock()
                response.iter_content.return_value = [data]
                with patch.object(driver, '_list_id', side_effect=list_id) as listed, \
                        patch.object(driver, '_request', side_effect=request), \
                        patch.object(driver.session, 'get', return_value=response), \
                        patch.object(jobClient.taskService.refreshService, 'refresh_after_task'):
                    owner = jobClient.JobClient(jobMapper.getJobById(job))
                    self.assertTrue(owner.doJob())
                    if not owner.runLock.acquire(timeout=15):
                        owner.abortJob()
                        self.assertTrue(owner.runLock.acquire(timeout=12), 'job did not stop')
                        owner.runLock.release()
                        self.fail('job did not finish')
                    owner.runLock.release()
                self.assertTrue(listed.call_count >= 3)
                self.assertTrue({'old', 'old-sub'}.isdisjoint(call.args[0] for call in listed.call_args_list))
                self.assertFalse((target / 'branch' / 'obsolete').exists())
                self.assertEqual((target / 'branch' / 'nested' / 'real.txt').read_bytes(), data)
                with sqlite3.connect(database) as db:
                    self.assertEqual((2,), db.execute('select status from job_task where jobId=?', (job,)).fetchone())
