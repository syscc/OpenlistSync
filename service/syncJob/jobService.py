"""
@Author：dr34m
@Date  ：2024/7/9 17:17 
"""
import json
import logging
import threading

from common.LNG import G
from mapper import jobMapper
from service.syncJob import jobClient

# 作业客户端列表，key为jobId,value为jobClient
jobClientList = {}
_clientRegistryLock = threading.RLock()
MAX_SQLITE_INTEGER = 9223372036854775807


def normalizeFileSize(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise Exception(G('file_size_invalid'))
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and value.is_integer():
        result = int(value)
    elif isinstance(value, str) and value.isdigit():
        result = int(value)
    else:
        raise Exception(G('file_size_invalid'))
    if result < 0 or result > MAX_SQLITE_INTEGER:
        raise Exception(G('file_size_invalid'))
    return result


def initJob():
    """
    用于启动后寻找任务，修改异常终止状态，启动启用的任务
    :return:
    """
    from service.syncJob import jobLinks
    logger = logging.getLogger()
    jobMapper.updateJobTaskStatusByStatus()
    jobList = jobMapper.getJobList()
    for item in jobList:
        try:
            logger.info(f"正在添加jobId为{item['id']}的任务")
            addJobClient(item, True)
        except Exception as e:
            logger.error(f"添加任务过程中报错")
            logger.exception(e)
    jobLinks.startScheduler()


def getJobClientById(jobId):
    """
    获取作业客户端
    :param jobId:
    :return:
    """
    jobId = int(jobId)
    with _clientRegistryLock:
        if jobId not in jobClientList:
            jobClientList[jobId] = jobClient.JobClient(jobMapper.getJobById(jobId))
        return jobClientList[jobId]


def cleanJobInput(job):
    """
    清洗输入的数据
    :param job: job对象
    :return:
    """
    # 支持 cronExpr 字段：按 5/6 段表达式解析为 APScheduler 字段
    try:
        if job.get('isCron') == 1 and isinstance(job.get('cronExpr', None), str):
            expr = job.get('cronExpr', '').strip()
            if expr != '':
                parts = [p for p in expr.split(' ') if p.strip() != '']
                if len(parts) == 6:
                    job['second'] = parts[0]
                    job['minute'] = parts[1]
                    job['hour'] = parts[2]
                    job['day'] = parts[3]
                    job['month'] = parts[4]
                    job['day_of_week'] = parts[5]
                elif len(parts) == 5:
                    job['second'] = '0'
                    job['minute'] = parts[0]
                    job['hour'] = parts[1]
                    job['day'] = parts[2]
                    job['month'] = parts[3]
                    job['day_of_week'] = parts[4]
                else:
                    raise Exception(G('cron_lost'))
            # cronExpr 仅作为辅助输入，不参与持久化
            if 'cronExpr' in job:
                del job['cronExpr']
    except Exception:
        # 解析失败时交由后续校验抛错
        pass
    # sourceMode 兼容旧作业默认值，只允许整数 0/1（或清理空格后的对应字符串）。
    job.setdefault('sourceMode', 0)
    sourceMode = job['sourceMode']
    if isinstance(sourceMode, bool):
        raise Exception('sourceMode must be 0 or 1')
    if isinstance(sourceMode, str):
        sourceMode = sourceMode.strip()
        if sourceMode not in ('0', '1'):
            raise Exception('sourceMode must be 0 or 1')
        sourceMode = int(sourceMode)
    elif type(sourceMode) is not int or sourceMode not in (0, 1):
        raise Exception('sourceMode must be 0 or 1')
    job['sourceMode'] = sourceMode
    # 统一补齐缺失的 cron 相关字段，避免 SQL 命名绑定缺失
    for k in ['year', 'month', 'day', 'week', 'day_of_week', 'hour', 'minute', 'second', 'start_date', 'end_date']:
        if k not in job:
            job[k] = None
    if job['isCron'] == 2 and job['enable'] != 1:
        job['enable'] = 1
    for key, value in job.items():
        if type(value) == str:
            if value.strip() == '':
                job[key] = None
            else:
                job[key] = value.strip()
    if job['exclude'] is not None:
        job['exclude'] = ":".join([item.strip() for item in job['exclude'].split(':')])
    job.setdefault('minFileSize', None)
    job.setdefault('maxFileSize', None)
    job['minFileSize'] = normalizeFileSize(job['minFileSize'])
    job['maxFileSize'] = normalizeFileSize(job['maxFileSize'])
    if (job['minFileSize'] is not None
            and job['maxFileSize'] is not None
            and job['minFileSize'] > job['maxFileSize']):
        raise Exception(G('file_size_range_invalid'))


def addJobClient(job, isInit=False):
    """
    新增作业客户端
    :param isInit: 是否是初始化过程
    :param job: {
        enable: 1,
        srcPath: '',
        dstPath: '',
        openlistId: null,
        speed: 0,
        method: 0,
        interval: 60
    }
    :return:
    """
    cleanJobInput(job)
    client = jobClient.JobClient(job, isInit)
    global jobClientList
    with _clientRegistryLock:
        jobClientList[int(client.jobId)] = client


def editJobClient(job):
    """
    编辑作业客户端
    :param job: {
        id: 1,
        enable: 1,
        srcPath: '',
        dstPath: '',
        openlistId: null,
        speed: 0,
        method: 0,
        interval: 60
    }
    """
    jobId = int(job['id'])
    cleanJobInput(job)
    client = getJobClientById(jobId)
    # A running task owns the lock until its results and snapshot are finalised.
    if not client.runLock.acquire(False):
        raise Exception(G('job_running'))
    newClient = None
    try:
        global jobClientList
        # Build the replacement before publishing the database change so a
        # scheduler/config failure leaves the old idle client usable.
        newClient = jobClient.JobClient(job, runLock=client.runLock)
        try:
            jobMapper.updateJob(job)
        except Exception:
            newClient.stopJob(remove=True)
            raise
        client.stopJob(remove=True)
        with _clientRegistryLock:
            jobClientList[jobId] = newClient
    finally:
        client.runLock.release()


def doAllJobManual():
    """
    手动执行所有未禁用的作业
    :return:
    """
    jobList = jobMapper.getEnableJobList()
    if not jobList:
        raise Exception(G('no_job_for_run'))
    for jobItem in jobList:
        client = getJobClientById(jobItem['id'])
        if client.job['enable'] == 1:
            client.doManual()


def doJobManual(jobId):
    """
    手动执行作业
    :param jobId:
    :return:
    """
    client = getJobClientById(jobId)
    if client.job['enable'] != 1:
        raise Exception(G('disabled_job_cannot_run'))
    client.doManual()


def retryFiles(taskId, itemId=None):
    """Start a silent retry run for one or all failed file rows."""
    sourceTask = jobMapper.getJobTaskById(taskId)
    if sourceTask.get('status', 0) <= 1:
        raise Exception('Cannot retry items while the source task is still running.')
    items = jobMapper.getFailedJobTaskItems(taskId, itemId)
    if itemId is not None and not items:
        raise Exception('The selected item is not an eligible failed file.')
    if not items:
        return {'id': None, 'count': 0}
    client = getJobClientById(sourceTask['jobId'])
    if client.job.get('enable') != 1:
        raise Exception(G('disabled_job_cannot_run'))
    return client.retryFiles(items)


def removeJobClient(jobId):
    """
    删除作业
    :param jobId:
    :return:
    """
    jobId = int(jobId)
    client = getJobClientById(jobId)
    if not client.runLock.acquire(False):
        raise Exception(G('job_running'))
    try:
        client.stopJob(remove=True)
        jobMapper.deleteJob(jobId)
        global jobClientList
        with _clientRegistryLock:
            del jobClientList[jobId]
    finally:
        client.runLock.release()


def continueJob(jobId):
    """
    启用作业
    :param jobId:
    """
    client = getJobClientById(jobId)
    client.resumeJob()


def pauseJob(jobId):
    """
    禁用作业
    :param jobId:
    """
    client = getJobClientById(jobId)
    if client.job['isCron'] == 2:
        raise Exception(G('cannot_disable_manual_job'))
    client.stopJob()


def setScheduledJobsEnabled(enabled):
    changed = 0
    failed = []
    for job in jobMapper.getJobList():
        if job['isCron'] == 2 or bool(job['enable']) == enabled:
            continue
        try:
            (continueJob if enabled else pauseJob)(job['id'])
        except Exception:
            failed.append(job['id'])
            logging.getLogger().exception('Could not change scheduled job %s', job['id'])
        else:
            changed += 1
    return {'changed': changed, 'failed': failed}


def abortJob(jobId):
    """
    中止作业
    :param jobId:
    :return:
    """
    client = getJobClientById(jobId)
    client.abortJob()


def getJobList(req):
    """
    作业列表
    :param req: {
        'pageSize': 1,
        'pageNum': 2
    }
    :return:
    """
    res = jobMapper.getJobList(req)
    if isinstance(res, dict):
        data_list = res.get('list', res.get('dataList', []))
    else:
        data_list = res

    latestTasks = {
        task['jobId']: task for task in jobMapper.getLatestJobTaskList(
            [job['id'] for job in data_list]
        )
    }
    for job in data_list:
        task = latestTasks.get(job['id'])
        if task is None:
            job['lastTask'] = None
            continue
        taskNum = {}
        if task.get('taskNum'):
            try:
                parsed = json.loads(task['taskNum'])
                if isinstance(parsed, dict):
                    taskNum = parsed
            except (TypeError, ValueError):
                pass
        job['lastTask'] = {
            'id': task.get('id'),
            'jobId': task.get('jobId'),
            'status': task.get('status'),
            'runTime': task.get('runTime'),
            'createTime': task.get('createTime'),
            'errMsg': task.get('errMsg'),
            'allNum': taskNum.get('allNum', task.get('itemAllNum') or 0),
            'successNum': taskNum.get('successNum', task.get('itemSuccessNum') or 0),
            'failNum': taskNum.get('failNum', task.get('itemFailNum') or 0),
            'otherNum': taskNum.get('otherNum', task.get('itemOtherNum') or 0),
            'duration': taskNum.get('duration'),
            'endTime': taskNum.get('endTime'),
            'successFileNum': task.get('successFileNum') or 0,
            'successFileSize': task.get('successFileSize') or 0,
            'failFileSize': task.get('failFileSize') or 0,
        }

    if isinstance(res, dict):
        res.pop('list', None)
        res['jobList'] = data_list
        res['dataList'] = data_list
        return res
    return {'jobList': data_list, 'dataList': data_list}


def getJobCurrent(jobId, status=None, pageNum=None, pageSize=None):
    """
    获取当前作业正在执行中的任务的详情
    :param jobId:
    :param status: 状态
    :return:
    """
    client = getJobClientById(int(jobId))
    taskClient = client.currentJobTask
    if taskClient is not None:
        if status is None:
            return taskClient.getCurrent()
        else:
            return taskClient.getCurrentByStatus(int(status), pageNum, pageSize)
    return None
