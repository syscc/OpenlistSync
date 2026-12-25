import threading
from http.cookiejar import DefaultCookiePolicy

import requests
from requests.adapters import HTTPAdapter

from common.LNG import G
from common.intervalGate import IntervalGate


LIST_PAGE_SIZE = 200


def checkExs(path, rts, spec):
    prefix = path.strip('/')
    return {name: value for name, value in rts.items()
            if not spec.match_file((prefix + '/' if prefix else '') + name)}


class OpenListClient:
    def __init__(self, url, token, openlistId=None):
        self.url = url
        self.user = None
        self.openlistId = openlistId
        self.token = token
        self.waitGate = IntervalGate()
        self._session = requests.Session()
        self._session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=128)
        self._session.mount('http://', adapter)
        self._session.mount('https://', adapter)
        self._session_condition = threading.Condition()
        self._active_requests = 0
        self._closed = False
        try:
            self.getUser()
        except Exception:
            self.close()
            raise

    def close(self):
        """Stop new requests and close the pool after in-flight requests finish."""
        with self._session_condition:
            if self._closed:
                return
            self._closed = True
            while self._active_requests:
                self._session_condition.wait()
            self._session.close()

    def req(self, method, url, data=None, params=None):
        res = {
            'code': 500,
            'message': None,
            'data': None
        }
        headers = None
        if self.token is not None:
            headers = {
                'Authorization': self.token
            }
        with self._session_condition:
            if self._closed:
                raise RuntimeError('OpenList client is closed')
            self._active_requests += 1
        try:
            response = self._session.request(
                method, self.url + url, json=data, params=params, headers=headers, timeout=(60, 300))
            try:
                if response.status_code == 200:
                    res = response.json()
                else:
                    res['code'] = response.status_code
                    res['message'] = G('code_not_200')
            finally:
                response.close()
        except Exception as e:
            if 'Invalid URL' in str(e):
                raise Exception(G('address_incorrect'))
            elif 'Max retries' in str(e):
                raise Exception(G('openlist_connect_fail'))
            raise Exception(e)
        finally:
            with self._session_condition:
                self._active_requests -= 1
                if not self._active_requests:
                    self._session_condition.notify_all()
        if res['code'] != 200:
            if res['code'] == 401:
                raise Exception(G('openlist_un_auth'))
            if url in ('/api/fs/list', '/api/fs/get') and (res['code'] == 404 or
                    str(res.get('message') or '').lower().split(': ')[-1] in ('object not found', 'file not found', 'no such file or directory')):
                raise FileNotFoundError('404 storage entry not found')
            raise Exception(G('openlist_fail_code_reason').format(res['code'], res['message']))
        return res['data']

    def post(self, url, data=None, params=None):
        return self.req('post', url, data, params)

    def get(self, url, params=None):
        return self.req('get', url, params=params)

    def getUser(self):
        self.user = self.get('/api/me')['username']

    def updateOpenListId(self, openlistId):
        self.openlistId = openlistId

    def checkWait(self, path, scanInterval=0):
        if scanInterval:
            self.waitGate.wait(path.strip('/').partition('/')[0], scanInterval)

    def _directoryEntries(self, path, useCache=0, scanInterval=0):
        page = 1
        received = 0
        expected = None
        seen = set()
        while True:
            self.checkWait(path, scanInterval)
            response = self.post('/api/fs/list', data={
                'path': path,
                'page': page,
                'per_page': LIST_PAGE_SIZE,
                'refresh': page == 1 and useCache != 1,
            })
            if not isinstance(response, dict) or 'content' not in response:
                raise Exception(f"Incomplete directory listing for {path}: invalid page {page}")
            entries = response['content']
            total = response.get('total')
            if entries is None and total == 0:
                entries = []
            if not isinstance(entries, list):
                raise Exception(f"Incomplete directory listing for {path}: invalid page {page}")
            if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
                raise Exception(f"Incomplete directory listing for {path}: invalid total on page {page}")
            if page == 1:
                expected = total
            elif total != expected:
                raise Exception(f"Incomplete directory listing for {path}: total changed on page {page}")
            received += len(entries)
            if expected is not None and received > expected:
                raise Exception(f"Incomplete directory listing for {path}: entries exceed total")
            if not entries and expected is not None and received < expected:
                raise Exception(f"Incomplete directory listing for {path}: empty page before total")
            for item in entries:
                if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not item['name']:
                    raise Exception(f"Incomplete directory listing for {path}: invalid entry on page {page}")
                if item['name'] in ('.', '..') or any(c in item['name'] for c in ('/', '\\', '\x00')):
                    raise ValueError(f'Incomplete directory listing for {path}: invalid entry on page {page}')
                if item['name'] in seen:
                    raise Exception(f"Incomplete directory listing for {path}: duplicate name {item['name']}")
                if (type(item.get('is_dir')) is not bool or not item['is_dir'] and
                        (type(item.get('size')) is not int or item['size'] < 0)):
                    raise Exception(f"Incomplete directory listing for {path}: invalid entry {item['name']}")
                seen.add(item['name'])
            yield from entries
            if (expected is not None and received == expected) or not entries:
                return
            page += 1

    def fileListDetailApi(self, path, useCache=0, scanInterval=0, spec=None, rootPath=None):
        details = {}
        for item in self._directoryEntries(path, useCache, scanInterval):
            name = f"{item['name']}/" if item['is_dir'] else item['name']
            details[name] = {
                'is_dir': bool(item['is_dir']),
                'size': None if item['is_dir'] else item.get('size'),
                'hash_info': item.get('hash_info'),
                'hash': item.get('hash'),
                'sha1': item.get('sha1'),
                'md5': item.get('md5'),
                'sha256': item.get('sha256'),
                'modified': item.get('modified'),
                'updated_at': item.get('updated_at'),
            }
        if spec and details:
            root = (rootPath or path).rstrip('/')
            directory = path.rstrip('/')
            if directory != root and not directory.startswith(root + '/'):
                raise ValueError('listing is outside the filter root')
            details = checkExs(directory[len(root):], details, spec)
        return details

    def fileListApi(self, path, useCache=0, scanInterval=0, spec=None, rootPath=None):
        details = self.fileListDetailApi(path, useCache, scanInterval, spec, rootPath)
        return {name: {} if detail['is_dir'] else detail['size'] for name, detail in details.items()}

    def filePathList(self, path):
        return [{'path': item['name']} for item in self._directoryEntries(path) if item['is_dir']]

    def fileInfo(self, path):
        return self.post('/api/fs/get', data={
            'path': path,
            'refresh': True
        })

    def pathExists(self, path, isDir=None):
        info = self.fileInfo(path)
        if isDir is None:
            return True
        return bool(info.get('is_dir')) == bool(isDir)

    def mkdir(self, path, scanInterval=0):
        self.checkWait(path, scanInterval)
        return self.post('/api/fs/mkdir', data={
            'path': path
        })

    def deleteFile(self, path, names, scanInterval=0):
        self.checkWait(path, scanInterval)
        for name in names:
            if not isinstance(name, str) or not name or name in ('.', '..') or any(c in name for c in '/\\\0'):
                raise ValueError('invalid file name')
            info = self.fileInfo(path.rstrip('/') + '/' + name)
            if not isinstance(info, dict) or info.get('is_dir') is not False:
                raise IsADirectoryError('expected a file; refusing recursive OpenList removal')
        self.post('/api/fs/remove', data={
            'names': names,
            'dir': path
        })

    def copyFile(self, srcDir, dstDir, name):
        tasks = self.post('/api/fs/copy', data={
            'src_dir': srcDir,
            'dst_dir': dstDir,
            'overwrite': True,
            'names': [name]
        })['tasks']
        if tasks:
            return tasks[0]['id']
        else:
            return None

    def moveFile(self, srcDir, dstDir, name):
        tasks = self.post('/api/fs/move', data={
            'src_dir': srcDir,
            'dst_dir': dstDir,
            'overwrite': True,
            'names': [name]
        })['tasks']
        if tasks:
            return tasks[0]['id']
        else:
            return None

    def taskInfo(self, taskId):
        return self.post('/api/admin/task/copy/info', params={'tid': taskId})

    def copyTaskDone(self):
        return self.get('/api/admin/task/copy/done')

    def copyTaskUnDone(self):
        return self.get('/api/admin/task/copy/undone')

    def copyTaskRetry(self, taskId):
        self.post('/api/admin/task/copy/retry', params={'tid': taskId})

    def copyTaskClearSucceeded(self):
        self.post('/api/admin/task/copy/clear_succeeded')

    def copyTaskDelete(self, taskId):
        self.post('/api/admin/task/copy/delete', params={'tid': taskId})

    def copyTaskCancel(self, taskId):
        self.post('/api/admin/task/copy/cancel', params={'tid': taskId})
