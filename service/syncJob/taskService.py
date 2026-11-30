import json
import logging
import threading
import time

from common import commonUtils
from common.LNG import G
from mapper import jobMapper, jobLinkMapper
from service.notify import notifyService
from service.webhook import refreshService
from service.system import syncStats


def updateJobTaskStatus(taskId, status, errMsg=None, taskList=None, createTime=None, silent=False):
    """
    任务状态更新，任务完成后的操作，此处status一定大于1
    :param taskId: 任务id
    :param status: 状态码：0-等待中，1-进行中，2-成功，3-完成（部分失败），4-因重启而中止，5-超时，6-失败
    :param taskList: 任务列表
    :param createTime: 任务创建时间
    :param errMsg: 错误消息
    :return:
    """
    endTime = int(time.time())
    duration = int(endTime - createTime) if createTime is not None else None
    if status not in (2, 3):
        jobMapper.updateJobTaskStatus(taskId, status, errMsg)
    elif silent:
        jobLinkMapper.markTaskTerminal(taskId, status, errMsg)
    else:
        try:
            queued = jobLinkMapper.finishAndEnqueue(taskId, status, errMsg, endTime)
        except Exception:
            # A failed dispatch commit must never be reported as a successful run.
            logging.getLogger().exception(G('link_dispatch_failed'))
            status = 6
            errMsg = G('link_dispatch_failed')
            jobMapper.updateJobTaskStatus(taskId, status, errMsg)
        else:
            if not queued:
                return
    notifyList = [] if silent else notifyService.getNotifyList(True)
    job = jobMapper.getJobByTaskId(taskId)
    contextExt = ''
    if taskList is not None:
        sumSize = sum(item['fileSize'] for item in taskList[2] if item['fileSize'] is not None)
        if duration is not None:
            hours, minutes, seconds = commonUtils.convertSeconds(duration)
            durationText = G('hms').format(hours, minutes, seconds)
            contextExt = G('task_end_msg_content_ext').format(
                durationText, commonUtils.convertBytes(sumSize))
        taskNum = {
            'waitNum': 0,
            'runningNum': 0,
            'successNum': len(taskList[2]),
            'failNum': len(taskList[7]),
            'otherNum': len(taskList[-1]),
            'allNum': len(taskList[2]) + len(taskList[7]) + len(taskList[-1]),
            'duration': duration,
            'sumSize': sumSize
        }
    else:
        taskNum = getCuTaskNum(taskId)
    taskNum['endTime'] = endTime
    jobMapper.updateJobTaskNumMany([{
        'taskId': taskId,
        'taskNum': json.dumps(taskNum)
    }])
    if status in (2, 3) and not silent and taskList is not None:
        try:
            syncStats.report(taskList[2])
        except Exception:
            pass  # Reporting must never affect task completion.
    statusName = G('task_status')[status]
    if not silent and notifyList:
        # 无需同步标识
        needNotSync = False
        if status == 2 and taskNum['allNum'] == 0:
            needNotSync = True
            statusName = G('task_status')[8]
        if job['remark']:
            statusName = f"{job['remark']}: {statusName}"
        title = G('task_end_msg_title').format(statusName)
        content = G('task_end_msg_content').format(
            job['srcPath'], job['dstPath'].replace(':', '、'), taskNum['allNum'], taskNum['successNum'],
            taskNum['failNum'])
        if createTime is not None:
            content = content + contextExt
        if 3 < status < 6 or status == 7:
            content += G('task_end_msg_error').format(statusName)
        elif status == 6 and errMsg is not None:
            content += G('task_end_msg_error').format(errMsg)
        hasFailure = status in (3, 5, 6) or taskNum['failNum'] > 0
        for notify in notifyList:
            if notify.get('onlyFailed') and not hasFailure:
                continue
            try:
                notifyService.sendNotify(notify, title, content, needNotSync)
                logging.getLogger().info(
                    "Task completion notification sent: taskId=%s, notifyId=%s",
                    taskId, notify.get('id'))
            except Exception as e:
                logger = logging.getLogger()
                logger.error(G('notify_error').format(str(e)))
    if not silent:
        try:
            if status in [2, 3] and job:
                threading.Thread(target=refreshService.refresh_after_task, args=(job, status)).start()
        except Exception:
            pass


def getTaskList(req):
    """
    任务列表
    :param req: {
        'id': 1,
        'pageSize': 1,
        'pageNum': 2
    }
    :return: {id, jobId, status, runTime, createTime}
    """
    jobTaskList = jobMapper.getJobTaskList(req)
    if isinstance(jobTaskList, dict):
        data_list = jobTaskList.get('list', jobTaskList.get('dataList', []))
    else:
        data_list = jobTaskList

    statsByTask = {item['id']: {} for item in data_list}
    for row in jobMapper.getTaskFileStats([item['id'] for item in data_list]):
        statsByTask.setdefault(row['taskId'], {})[row['operation']] = {
            'count': row['num'],
            'size': row['bytes'],
        }

    # 需要更新任务数的列表（适配旧版本）
    needUpdateList = []
    for item in data_list:
        if item['taskNum']:
            taskNum = json.loads(item['taskNum'])
        else:
            taskNum = getCuTaskNum(item['id'])
            if item['status'] > 1:
                needUpdateList.append({
                    'taskId': item['id'],
                    'taskNum': json.dumps(taskNum)
                })
        for k, v in taskNum.items():
            item[k] = v
        item['fileStats'] = statsByTask.get(item['id'], {})
        if item['status'] > 1:
            start = item.get('runTime') or item.get('createTime')
            if start is not None:
                if item.get('endTime') is None and item.get('duration') is not None:
                    item['endTime'] = start + item['duration']
                elif item.get('duration') is None and item.get('endTime') is not None:
                    item['duration'] = max(0, item['endTime'] - start)
    if needUpdateList:
        updateThread = threading.Thread(target=jobMapper.updateJobTaskNumMany, args=(needUpdateList,))
        updateThread.start()
    if isinstance(jobTaskList, dict):
        jobTaskList.pop('list', None)
        jobTaskList['taskList'] = data_list
        jobTaskList['dataList'] = data_list
        return jobTaskList
    return {'taskList': data_list, 'dataList': data_list}


def getCuTaskNum(taskId):
    return {
        'waitNum': jobMapper.getJobTaskCountByStatus(taskId, 0),
        'runningNum': jobMapper.getJobTaskCountByStatus(taskId, 1),
        'successNum': jobMapper.getJobTaskCountByStatus(taskId, 2),
        'failNum': jobMapper.getJobTaskCountByStatus(taskId, 7),
        'otherNum': jobMapper.getJobTaskCountByOther(taskId),
        'allNum': jobMapper.getJobTaskCountByAll(taskId)
    }


def removeTask(taskId):
    """
    删除任务
    :param taskId:
    :return:
    """
    jobMapper.deleteJobTaskByTaskId(taskId)


def getTaskItemList(req):
    """
    任务详情列表
    :param req: {
        'taskId': 1,
        'pageSize': 1,
        'pageNum': 2
    }
    :return:
    """
    res = jobMapper.getJobTaskItemList(req)
    try:
        res['jobId'] = jobMapper.getJobByTaskId(req['taskId'])['id']
    except Exception:
        res['jobId'] = None
    data_list = res.pop('list')
    res['taskItemList'] = data_list
    res['dataList'] = data_list
    return res
