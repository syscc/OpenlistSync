"""
@Author：dr34m
@Date  ：2024/7/9 17:18 
"""
import json
import posixpath
import sqlite3
import time

from common import sqlBase
from common.LNG import G


SOURCE_SNAPSHOT_FIELDS = (
    'openlistId', 'srcPath', 'dstPath', 'method', 'exclude', 'minFileSize', 'maxFileSize'
)


def sourceSnapshotIdentity(job, globalExclude=None):
    """Build a stable identity for settings that affect the source view or its destinations."""
    identity = {key: job.get(key) for key in SOURCE_SNAPSHOT_FIELDS}
    identity['globalExclude'] = globalExclude
    for key in ('openlistId', 'method', 'minFileSize', 'maxFileSize'):
        value = identity[key]
        if value is not None:
            try:
                identity[key] = int(value)
            except (TypeError, ValueError):
                pass
    return identity


def _source_snapshot_identity_json(identity):
    return json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _snapshot_row(jobId, entry):
    path = entry.get('path')
    if not isinstance(path, str) or not path or path.startswith('/') or '\\' in path:
        raise ValueError('snapshot path must be a normalized relative virtual path')
    normalized = posixpath.normpath(path)
    if normalized != path or normalized in ('.', '..') or normalized.startswith('../'):
        raise ValueError('snapshot path must be a normalized relative virtual path')
    isDir = bool(entry.get('isDir', entry.get('is_dir', False)))
    size = None if isDir else entry.get('size')
    if not isDir and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
        raise ValueError('snapshot file size must be a non-negative integer')
    fingerprint = entry.get('fingerprint')
    return int(jobId), path, int(isDir), size, None if fingerprint is None else str(fingerprint)


def getJobList(params=None):
    # 作业列表
    return sqlBase.fetchall_to_page("select * from job order by createTime desc ", params)


def getEnableJobList():
    """
    获取未禁用的作业列表
    :return:
    """
    return sqlBase.fetchall_to_table("select * from job where enable=1")


def getJobById(jobId):
    # 作业详情
    rst = sqlBase.fetchall_to_table("select * from job where id=?", (jobId,))
    if rst:
        return rst[0]
    else:
        raise Exception(G('job_not_found'))


def getJobByTaskId(taskId):
    """
    通过任务id获取作业详情
    :param taskId: 任务id
    :return:
    """
    rst = sqlBase.fetchall_to_table("select * from job where id in (select jobId from job_task where id = ?)",
                                    (taskId,))
    if rst:
        return rst[0]
    else:
        raise Exception(G('job_not_found'))


def addJob(job):
    # 新增作业
    params = dict(job)
    params.setdefault('sourceMode', 0)
    return sqlBase.execute_insert("insert into job (enable, remark, srcPath, dstPath, openlistId, useCacheT, "
                                  "scanIntervalT, useCacheS, scanIntervalS, method, sourceMode, interval"
                                  ",isCron, year, month, day, week, day_of_week, hour, minute, second, "
                                  "start_date, end_date, exclude, minFileSize, maxFileSize) "
                                  "VALUES (:enable, :remark, :srcPath, :dstPath, :openlistId, :useCacheT, "
                                  ":scanIntervalT, :useCacheS, :scanIntervalS, :method, :sourceMode, :interval, "
                                  ":isCron, :year, :month, :day, :week, :day_of_week, :hour, :minute, :second, "
                                  ":start_date, :end_date, :exclude, :minFileSize, :maxFileSize)", params)


@sqlBase.connect_sql
def updateJob(conn, job, clearSourceSnapshot=None):
    # 更新作业及必要时清除快照，避免新配置与旧快照之间出现提交窗口。
    params = dict(job)
    params.setdefault('sourceMode', 0)
    try:
        conn.execute('begin immediate')
        columns = ', '.join(SOURCE_SNAPSHOT_FIELDS)
        oldRow = conn.execute(f"select {columns} from job where id=?", (params['id'],)).fetchone()
        if oldRow is None:
            raise Exception(G('job_not_found'))
        oldJob = dict(zip(SOURCE_SNAPSHOT_FIELDS, oldRow))
        shouldClear = (sourceSnapshotIdentity(oldJob) != sourceSnapshotIdentity(params)
                       if clearSourceSnapshot is None else bool(clearSourceSnapshot))
        conn.execute(
            "update job set enable=:enable, remark=:remark, srcPath=:srcPath, dstPath=:dstPath, openlistId=:openlistId, "
            "useCacheT=:useCacheT, scanIntervalT=:scanIntervalT, useCacheS=:useCacheS, scanIntervalS=:scanIntervalS, "
            "method=:method, sourceMode=:sourceMode, interval=:interval, isCron=:isCron, year=:year, "
            "month=:month, day=:day, week=:week, day_of_week=:day_of_week, hour=:hour, minute=:minute, "
            "second=:second, start_date=:start_date, end_date=:end_date, exclude=:exclude, "
            "minFileSize=:minFileSize, maxFileSize=:maxFileSize where id=:id",
            params,
        )
        if shouldClear:
            conn.execute('delete from job_source_snapshot where jobId=?', (params['id'],))
            conn.execute('delete from job_source_snapshot_meta where jobId=?', (params['id'],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def updateJobEnable(jobId, enable):
    # 更新作业执行状态
    sqlBase.execute_update("update job set enable = ? where id = ?", (enable, jobId))


@sqlBase.connect_sql
def deleteJob(conn, jobId):
    # 删除作业与快照原子完成。
    try:
        conn.execute('begin immediate')
        conn.execute('delete from job_source_snapshot where jobId=?', (jobId,))
        conn.execute('delete from job_source_snapshot_meta where jobId=?', (jobId,))
        conn.execute("delete from job_task_item where "
                     "taskId in (select id from job_task where jobId=?)", (jobId,))
        conn.execute('delete from job_task where jobId=?', (jobId,))
        conn.execute('delete from job where id=?', (jobId,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@sqlBase.connect_sql
def getSourceSnapshot(conn, jobId):
    conn.execute('begin')
    try:
        metaRow = conn.execute(
            'select jobId, initialized, scanTime, entryCount, fullScanTime, identity '
            'from job_source_snapshot_meta where jobId=?', (jobId,)).fetchone()
        meta = (dict(zip(('jobId', 'initialized', 'scanTime', 'entryCount', 'fullScanTime', 'identity'), metaRow))
                if metaRow else {'jobId': int(jobId), 'initialized': 0, 'scanTime': None,
                                 'entryCount': 0, 'fullScanTime': None, 'identity': None})
        rows = conn.execute(
            'select path, isDir, size, fingerprint from job_source_snapshot where jobId=? order by path',
            (jobId,))
        entries = []
        for path, isDir, size, fingerprint in rows:
            entry = {'path': path, 'isDir': isDir, 'size': size}
            if fingerprint is not None:
                entry['fingerprint'] = fingerprint
            entries.append(entry)
        conn.commit()
        return {'meta': meta, 'entries': entries}
    except Exception:
        conn.rollback()
        raise


@sqlBase.connect_sql
def replaceSourceSnapshot(conn, jobId, entries, identity, fullScan):
    identityJson = _source_snapshot_identity_json(identity)
    scanTime = int(time.time())
    try:
        conn.execute('begin immediate')
        columns = ', '.join(SOURCE_SNAPSHOT_FIELDS)
        jobRow = conn.execute(f'select {columns} from job where id=?', (jobId,)).fetchone()
        if jobRow is None:
            raise Exception(G('job_not_found'))
        globalRow = conn.execute(
            "select value from system_config where key='global_exclude'").fetchone()
        currentIdentity = sourceSnapshotIdentity(
            dict(zip(SOURCE_SNAPSHOT_FIELDS, jobRow)), globalRow[0] if globalRow else None)
        if currentIdentity != identity:
            raise RuntimeError(G('job_changed_during_sync'))
        conn.execute('delete from job_source_snapshot where jobId=?', (jobId,))
        conn.executemany(
            'insert into job_source_snapshot(jobId,path,isDir,size,fingerprint) values (?,?,?,?,?) '
            'on conflict(jobId,path) do update set isDir=excluded.isDir, size=excluded.size, '
            'fingerprint=excluded.fingerprint', (_snapshot_row(jobId, entry) for entry in entries))
        entryCount = conn.execute(
            'select count(*) from job_source_snapshot where jobId=?', (jobId,)).fetchone()[0]
        conn.execute(
            'insert into job_source_snapshot_meta(jobId,initialized,scanTime,entryCount,fullScanTime,identity) '
            'values (?,1,?,?,?,?) on conflict(jobId) do update set initialized=1, '
            'scanTime=excluded.scanTime, entryCount=excluded.entryCount, '
            'fullScanTime=case when ? then excluded.fullScanTime '
            'else job_source_snapshot_meta.fullScanTime end, identity=excluded.identity',
            (jobId, scanTime, entryCount, scanTime if fullScan else None, identityJson, 1 if fullScan else 0),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'jobId': int(jobId), 'initialized': 1, 'scanTime': scanTime,
            'entryCount': entryCount, 'fullScanTime': scanTime if fullScan else None,
            'identity': identityJson}


@sqlBase.connect_sql
def checkpointSourceFile(conn, jobId, entry, identity, directories=()):
    """Advance one delivered source file without declaring the full scan complete.

    A checkpoint is only allowed when the job and global exclusions still match the
    identity captured at scan time.  The meta row is created uninitialised so a
    crash during a first run still forces a full comparison next time.
    """
    fileRow = _snapshot_row(jobId, entry)
    directoryRows = (_snapshot_row(jobId, dict(item, isDir=1, size=None)) for item in directories)
    identityJson = _source_snapshot_identity_json(identity)
    try:
        conn.execute('begin immediate')
        columns = ', '.join(SOURCE_SNAPSHOT_FIELDS)
        jobRow = conn.execute(f'select {columns} from job where id=?', (jobId,)).fetchone()
        if jobRow is None:
            raise Exception(G('job_not_found'))
        globalRow = conn.execute(
            "select value from system_config where key='global_exclude'").fetchone()
        currentIdentity = sourceSnapshotIdentity(
            dict(zip(SOURCE_SNAPSHOT_FIELDS, jobRow)), globalRow[0] if globalRow else None)
        if currentIdentity != identity:
            raise RuntimeError(G('job_changed_during_sync'))

        path = fileRow[1]
        existing = conn.execute(
            'select isDir from job_source_snapshot where jobId=? and path=?',
            (jobId, path)).fetchone()
        if existing and existing[0]:
            prefix = path + '/'
            conn.execute(
                'delete from job_source_snapshot where jobId=? and substr(path, 1, ?)=?',
                (jobId, len(prefix), prefix))
        conn.execute(
            'insert into job_source_snapshot(jobId,path,isDir,size,fingerprint) '
            'values (?,?,?,?,?) on conflict(jobId,path) do update set '
            'isDir=excluded.isDir, size=excluded.size, fingerprint=excluded.fingerprint',
            fileRow)
        for row in directoryRows:
            conn.execute(
                'insert or ignore into job_source_snapshot(jobId,path,isDir,size,fingerprint) '
                'values (?,?,?,?,?)', row)
            conn.execute(
                'update job_source_snapshot set isDir=1, size=NULL, fingerprint=? '
                'where jobId=? and path=?', (row[4], row[0], row[1]))

        entryCount = conn.execute(
            'select count(*) from job_source_snapshot where jobId=?', (jobId,)).fetchone()[0]
        conn.execute(
            'insert into job_source_snapshot_meta(jobId,initialized,scanTime,entryCount,fullScanTime,identity) '
            'values (?,0,?,?,NULL,?) on conflict(jobId) do update set '
            'scanTime=excluded.scanTime, entryCount=excluded.entryCount, identity=excluded.identity',
            (jobId, int(time.time()), entryCount, identityJson))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'jobId': int(jobId), 'initialized': 0, 'entryCount': entryCount}


@sqlBase.connect_sql
def clearSourceSnapshot(conn, jobId):
    try:
        conn.execute('begin immediate')
        conn.execute('delete from job_source_snapshot where jobId=?', (jobId,))
        conn.execute('delete from job_source_snapshot_meta where jobId=?', (jobId,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def updateJobTaskNumMany(taskNums):
    """
    批量更新任务的结果数量
    :param taskNums: [{
        'taskId': 1,
        'taskNum': ""
    }]
    :return:
    """
    sqlBase.execute_manny("update job_task set taskNum=:taskNum where id=:taskId", taskNums)


def getJobTaskList(req):
    # 获取任务列表
    return sqlBase.fetchall_to_page("select * from job_task where jobId=:id order by createTime desc ", req)


def getTaskFileStats(taskIds):
    """按任务和操作汇总已完成/失败的文件项目。"""
    if not taskIds:
        return []
    placeholders = ",".join("?" for _ in taskIds)
    return sqlBase.fetchall_to_table(f"""
        select taskId, operation, count(*) as num, coalesce(sum(fileSize), 0) as bytes
        from (
            select taskId,
                   case when status = 7 then 'failed'
                        when type = 0 then 'copy'
                        when type = 1 then 'delete'
                        when type = 2 then 'move' end as operation,
                   fileSize
            from job_task_item
            where taskId in ({placeholders})
              and isPath = 0 and status in (2, 7) and type in (0, 1, 2)
            union all
            select taskId, 'rapidUpload' as operation, fileSize
            from job_task_item
            where taskId in ({placeholders}) and isPath = 0 and status = 2
              and type in (0, 2) and rapidUpload = 1
        ) files
        group by taskId, operation
    """, tuple(taskIds) + tuple(taskIds))


def getLatestJobTaskList(jobIds):
    """获取每个指定作业的最新任务及其任务项汇总。"""
    if not jobIds:
        return []
    placeholders = ",".join("?" for _ in jobIds)
    return sqlBase.fetchall_to_table(f"""
        select task.id, task.jobId, task.status, task.errMsg, task.runTime,
               task.taskNum, task.createTime,
               count(item.id) as itemAllNum,
               coalesce(sum(case when item.status = 2 then 1 else 0 end), 0) as itemSuccessNum,
               coalesce(sum(case when item.status = 7 then 1 else 0 end), 0) as itemFailNum,
               coalesce(sum(case when item.id is not null and item.status not in (0, 1, 2, 7)
                                 then 1 else 0 end), 0) as itemOtherNum,
               count(case when item.status = 2 and item.isPath = 0 and item.type in (0, 2)
                          then 1 end) as successFileNum,
               coalesce(sum(case when item.status = 2 and item.isPath = 0 and item.type in (0, 2)
                                 then item.fileSize end), 0) as successFileSize,
               coalesce(sum(case when item.status = 7 and item.isPath = 0
                                 then item.fileSize end), 0) as failFileSize
        from job_task task
        left join job_task_item item on item.taskId = task.id
        where task.id in (
            select (select recent.id from job_task recent
                    where recent.jobId = job.id
                    order by recent.createTime desc, recent.id desc limit 1)
            from job where job.id in ({placeholders})
        )
        group by task.id
    """, tuple(jobIds))


def getJobTaskCountByStatus(taskId, status):
    return sqlBase.fetch_first_val("select count(id) from job_task_item where status=? "
                                   "and taskId=?", (status, taskId))


def getJobTaskCountByOther(taskId):
    return sqlBase.fetch_first_val("select count(id) from job_task_item where "
                                   "status not in (0,1,2,7) and taskId=?", (taskId,))


def getJobTaskCountByAll(taskId):
    return sqlBase.fetch_first_val("select count(id) from job_task_item where taskId=?", (taskId,))


def getJobTaskById(taskId):
    rst = sqlBase.fetchall_to_table("select * from job_task where id=?", (taskId,))
    if rst:
        return rst[0]
    else:
        raise Exception(G('task_not_found'))


def addJobTask(jobTask):
    return sqlBase.execute_insert("insert into job_task (jobId, runTime) "
                                  "VALUES (:jobId, :runTime)", jobTask)


def updateJobTaskStatus(taskId, status, errMsg=None):
    sqlBase.execute_update(f"update job_task set status=?, errMsg=? where id=?", (status, errMsg, taskId))


@sqlBase.connect_sql
def markTaskTerminal(conn, taskId, status, errMsg):
    conn.execute('begin immediate')
    cursor = conn.execute('update job_task set status=?,errMsg=? where id=? and status in (0,1)',
                          (status, errMsg, taskId))
    conn.commit()
    return cursor.rowcount == 1


@sqlBase.connect_sql
def updateJobTaskStatusByStatus(conn):
    conn.execute('begin immediate')
    conn.execute('update job_task_item set retryStatus=4,retryErrMsg=? where retryStatus in (0,1)',
                 ('Retry interrupted by restart.',))
    conn.execute('update job_task set status=4 where status in (0,1)')
    conn.commit()


def updateJobTaskStatusByStatusAndJobId(jobId):
    # 用于任务禁用，更新所有未完成的任务为中止
    sqlBase.execute_update("update job_task set status=4 where status in (0, 1) and jobId=?", (jobId,))


def deleteJobTaskByTaskId(taskId):
    sqlBase.execute_update("delete from job_task_item where taskId=?", (taskId,))
    sqlBase.execute_update("delete from job_task where id=?", (taskId,))


def deleteJobTaskByRunTime(runTime):
    sqlBase.execute_update("delete from job_task_item where taskId in "
                           "(select id from job_task where runTime < ?)", (runTime,))
    sqlBase.execute_update("delete from job_task where runTime < ?", (runTime,))


@sqlBase.connect_sql
def addJobTaskItemMany(conn, jobTaskItemList, retryTaskId=None, moveResults=None):
    outcomes = {}

    def rows():
        for item in jobTaskItemList:
            row = {'originalItemId': None, 'deleteFingerprint': None, **item}
            row['rapidUpload'] = int(row.get('rapidUpload') == 1)
            if retryTaskId is not None and row['originalItemId'] is not None:
                outcomes[row['originalItemId']] = (row['status'], row['errMsg'])
            yield row

    conn.execute('begin immediate')
    conn.executemany(
        'insert into job_task_item (taskId,srcPath,dstPath,isPath,fileName,fileSize,type,openlistTaskId,status,'
        'errMsg,rapidUpload,originalItemId,deleteFingerprint) values (:taskId,:srcPath,:dstPath,:isPath,:fileName,'
        ':fileSize,:type,:openlistTaskId,:status,:errMsg,:rapidUpload,:originalItemId,:deleteFingerprint)', rows())
    if retryTaskId is not None:
        # Publish the latest outcomes and the new history rows in one transaction.
        outcomes.update(moveResults or {})
        conn.executemany('update job_task_item set retryStatus=?,retryProgress=?,retryErrMsg=? '
                         'where id=? and retryTaskId=? and status=7',
                         ((status, 100 if status == 2 else 0, error, oid, retryTaskId)
                          for oid, (status, error) in outcomes.items()))
        conn.execute('update job_task_item set retryStatus=7,retryErrMsg=? where retryTaskId=? and retryStatus in (0,1)',
                     ('Retry ended without a verified result.', retryTaskId))
    conn.commit()


def getJobTaskItemList(req):
    return sqlBase.fetchall_to_page(
        'select i.id,i.taskId,i.srcPath,i.dstPath,i.isPath,i.fileName,i.fileSize,i.type,i.openlistTaskId,'
        'i.status,i.progress,i.errMsg,i.rapidUpload,i.createTime,i.originalItemId,o.retryTaskId,o.retryStatus,'
        'o.retryProgress,o.retryErrMsg from job_task_item i left join job_task_item o '
        'on o.id=coalesce(i.originalItemId,i.id) where i.taskId=:taskId '
        + ''.join(f'and i.{key}=:{key} ' for key in ('status','type','rapidUpload') if key in req)
        + 'order by i.createTime desc,i.id desc', req)


def getFailedJobTaskItems(taskId, itemId=None):
    query = ('select distinct o.* from job_task_item i join job_task_item o on o.id=coalesce(i.originalItemId,i.id) '
             'where i.taskId=? and i.status=7 and o.status=7 and o.isPath=0 and o.type in (0,1,2) '
             "and o.fileName is not null and o.fileName!='' and coalesce(o.retryStatus,-1)!=2")
    params = [taskId]
    if itemId is not None:
        query += ' and i.id=?'
        params.append(itemId)
    return sqlBase.fetchall_to_table(query + ' order by o.id', tuple(params))


@sqlBase.connect_sql
def claimRetryItems(conn, jobId, candidates, retryTaskId=None):
    """Re-read eligibility under the write lock; a stale API selection cannot replay a success."""
    ids = list(dict.fromkeys(row['id'] for row in candidates))
    conn.row_factory = sqlite3.Row
    conn.execute('begin immediate')
    selected = {}
    for start in range(0, len(ids), 400):
        group = ids[start:start+400]
        marks = ','.join('?' for _ in group)
        rows = conn.execute('select i.* from job_task_item i join job_task t on t.id=i.taskId '
                            f'where t.jobId=? and t.status>1 and i.id in ({marks}) and i.status=7 and i.isPath=0 '
                            'and i.type in (0,1,2) and coalesce(i.retryStatus,-1) not in (0,1,2)', (jobId, *group))
        selected.update((row['id'], dict(row)) for row in rows)
    if not selected:
        return retryTaskId, []
    if retryTaskId is None:
        retryTaskId = conn.execute('insert into job_task(jobId,runTime) values(?,?)', (jobId, int(time.time()))).lastrowid
    elif not conn.execute('select 1 from job_task where id=? and jobId=? and status in (0,1)', (retryTaskId, jobId)).fetchone():
        raise ValueError('retry run is closed')
    conn.executemany('update job_task_item set retryTaskId=?,retryStatus=0,retryProgress=0,retryErrMsg=null where id=?',
                     [(retryTaskId, oid) for oid in selected])
    conn.commit()
    return retryTaskId, [selected[oid] for oid in ids if oid in selected]


def currentDeleteBaseline(originalId, taskId, fingerprint):
    return bool(sqlBase.fetch_first_val('select exists(select 1 from job_task_item where id=? and retryTaskId=? '
                                        'and retryStatus in (0,1) and deleteFingerprint=?)', (originalId, taskId, fingerprint)))

def retryProgress(originalId, taskId, progress):
    sqlBase.execute_update('update job_task_item set retryStatus=1,retryProgress=? where id=? and retryTaskId=? '
                           'and retryStatus in (0,1)', (progress, originalId, taskId))


def failRetryRun(taskId, reason):
    sqlBase.execute_update('update job_task_item set retryStatus=7,retryErrMsg=? where retryTaskId=? and retryStatus in (0,1)',
                           (reason, taskId))


def getUndoneJobTaskItemList(taskId):
    return sqlBase.fetchall_to_table("select * from job_task_item where taskId=? "
                                     "and status not in (2,4,7)", (taskId,))


def getUnSuccessJobTaskItemList(taskId):
    return sqlBase.fetchall_to_table("select * from job_task_item where taskId=? "
                                     "and status != 2", (taskId,))


def updateJobTaskItemStatusByIdMany(taskList):
    sqlBase.execute_manny("update job_task_item set status=:status, progress=:progress, errMsg=:errMsg "
                          "where id=:id", taskList)


def updateJobTaskItemByOpenlistTaskId(openlistTaskId, status, progress):
    sqlBase.execute_update("update job_task_item set status=?, progress=? "
                           "where openlistTaskId=?", (status, progress, openlistTaskId))
