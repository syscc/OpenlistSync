"""
@Author：dr34m
@Date  ：2024/7/10 12:10 
"""
from concurrent.futures import ThreadPoolExecutor

from tornado.concurrent import run_on_executor

from controller.baseController import BaseHandler, handle_request
from service.openlist import openlistService
from service.syncJob import jobService, taskService


class OpenList(BaseHandler):
    executor = ThreadPoolExecutor(1)

    @run_on_executor
    @handle_request
    def get(self, req):
        if 'openlistId' in req and 'path' in req:
            return openlistService.getChildPath(int(req['openlistId']), req['path'])
        return openlistService.getClientList()

    @run_on_executor
    @handle_request
    def post(self, req):
        if 'action' in req and req['action'] == 'mkdir':
            openlistId = req.get('openlistId')
            if openlistId is None:
                openlistId = req.get('id')
            return openlistService.mkdir(openlistId, req['path'])
        openlistService.addClient(req)

    @run_on_executor
    @handle_request
    def put(self, req):
        openlistService.updateClient(req)

    @run_on_executor
    @handle_request
    def delete(self, req):
        openlistService.removeClient(req['id'])


class Job(BaseHandler):
    executor = ThreadPoolExecutor(4)

    def allows_execution_key(self, req):
        # Check the same merged payload the handler will consume, before metadata is added.
        if (self.request.method != 'PUT' or self.request.path != '/svr/job' or self.request.query
                or not req.keys() <= {'pause', 'id'} or req.get('pause', False) is not None):
            return False
        if 'id' not in req:
            return True
        return type(req['id']) is int and req['id'] > 0

    @run_on_executor
    @handle_request
    def get(self, req):
        if 'id' in req:
            if 'current' in req:
                return jobService.getJobCurrent(req['id'], req.get('status', None), req.get('pageNum'), req.get('pageSize'))
            return taskService.getTaskList(req)
        elif 'taskId' in req:
            return taskService.getTaskItemList(req)
        return jobService.getJobList(req)

    @run_on_executor
    @handle_request
    def post(self, req):
        if req.get('action') in ('retryFile', 'retryAll'):
            if req.get('action') == 'retryFile' and req.get('itemId') is None:
                raise Exception('itemId is required for single-file retry')
            return jobService.retryFiles(req['taskId'], req.get('itemId'))
        if 'id' in req:
            jobService.editJobClient(req)
        else:
            jobService.addJobClient(req)

    @run_on_executor
    @handle_request
    def put(self, req):
        if req['pause'] is None:
            if 'id' in req:
                # 手动执行作业
                jobService.doJobManual(req['id'])
            else:
                # 手动执行所有作业
                jobService.doAllJobManual()
        elif type(req['pause']) is bool:
            if 'abort' in req:
                if req['pause'] is not True or 'id' not in req:
                    raise ValueError('abort requires a job ID')
                jobService.abortJob(req['id'])
            elif 'id' in req:
                (jobService.pauseJob if req['pause'] else jobService.continueJob)(req['id'])
            elif set(req) <= {'pause', '__user', '__lang'}:
                return jobService.setScheduledJobsEnabled(not req['pause'])
            else:
                raise ValueError('invalid bulk job update')
        else:
            raise ValueError('pause must be a boolean or null')

    @run_on_executor
    @handle_request
    def delete(self, req):
        if 'id' in req:
            jobService.removeJobClient(req['id'])
        elif 'taskId' in req:
            taskService.removeTask(req['taskId'])
