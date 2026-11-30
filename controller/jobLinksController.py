from concurrent.futures import ThreadPoolExecutor

from tornado.concurrent import run_on_executor

from controller.baseController import BaseHandler, handle_request
from common.LNG import G
from service.syncJob import jobLinks
from mapper import jobLinkMapper


class JobLinks(BaseHandler):
    executor = ThreadPoolExecutor(2)

    def _mutate(self, req):
        action = req.get('action')
        if action == 'remove':
            return jobLinkMapper.remove(int(req['id']))
        if action == 'clearLogs':
            return jobLinkMapper.clear(int(req['id']))
        if action == 'clearAllLogs':
            return jobLinkMapper.clear()
        raise ValueError(G('link_invalid_action'))

    @run_on_executor
    @handle_request
    def get(self, req):
        if 'id' in req:
            return jobLinks.history(int(req['id']), max(1, int(req.get('page', 1))))
        return jobLinkMapper.overview()

    @run_on_executor
    @handle_request
    def post(self, req):
        if 'action' in req:
            raise ValueError(G('link_invalid_action'))
        return jobLinks.create(req)

    @run_on_executor
    @handle_request
    def delete(self, req):
        return self._mutate(req)
