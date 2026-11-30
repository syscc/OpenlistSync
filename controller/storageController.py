from concurrent.futures import ThreadPoolExecutor

from tornado.concurrent import run_on_executor

from controller.baseController import BaseHandler, handle_request
from service.storage import discoveryService, storageService


class Storage(BaseHandler):
    executor = ThreadPoolExecutor(4)

    def set_default_headers(self):
        # One-time authorization results can carry a grant for the current editor.
        self.set_header('Cache-Control', 'no-store')

    @run_on_executor
    @handle_request
    def get(self, req):
        action = req.get("action")
        if action == "localBrowse":
            return discoveryService.localBrowse(req.get("path"))
        if action == "smbDiscover":
            return discoveryService.smbDiscover()
        if action is not None:
            raise ValueError("unknown storage action")
        if "types" in req:
            return storageService.getSupportedDrivers()
        if "engineId" not in req:
            raise ValueError("engineId is required")
        return storageService.getMountList(req["engineId"])

    @run_on_executor
    @handle_request
    def post(self, req):
        action = req.get("action")
        if action == "aliyunAuthStart":
            from service.storage import aliyunAuth
            return aliyunAuth.start(req["engineId"])
        if action == "aliyunAuthPoll":
            from service.storage import aliyunAuth
            return aliyunAuth.poll(req["engineId"], req["handle"])
        if action == "sftpTest":
            return storageService.testSftp(req)
        if action == "sftpBrowse":
            return storageService.browseSftp(req)
        if action == "smbShares":
            return storageService.discoverSmbShares(req)
        if action in ("aliyunBrowse", "aliyunMkdir"):
            return storageService.browseAliyun(req, create=action == "aliyunMkdir")
        if action in ("remoteBrowse", "remoteMkdir"):
            return storageService.remoteFolder(req, create=action == "remoteMkdir")
        if action in ("backingBrowse", "backingMkdir"):
            return storageService.backingFolder(req, create=action == "backingMkdir")
        if action in {"fileList", "fileMove", "fileRename", "fileTask", "fileCancel"}:
            return storageService.cloudFileOperation(req)
        if action is not None:
            raise ValueError("unknown storage action")
        return storageService.addMount(req)

    @run_on_executor
    @handle_request
    def put(self, req):
        storageService.updateMount(req)

    @run_on_executor
    @handle_request
    def delete(self, req):
        if "id" not in req:
            raise ValueError("id is required")
        storageService.removeMount(req["id"])
