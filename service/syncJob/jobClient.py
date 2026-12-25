"""
@Author：dr34m
@Date  ：2024/7/11 12:14 
"""
import heapq
import json
import logging
import math
import posixpath
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from pathspec import PathSpec
from pathspec.patterns.gitwildmatch import GitWildMatchPattern

from common.LNG import G
from common.config import getConfig
from common.directoryCache import source_listing
from common.fileFingerprint import contentHashes, contentHashesDiffer
from mapper import jobMapper
from service.openlist import openlistService
from service.engine import engineService
from service.syncJob import taskService
from service.syncJob.targetPreflight import TargetView, alias_key
from service.notify import notifyService
from service.system import configService

_scheduler = None
_schedulerLock = threading.Lock()
_BUILTIN_CANCEL_WAIT_TIMEOUT = 5.0
_MAX_WAITING_COPY = 4096
_OTHER_STATUSES = frozenset((3, 4, 5, 6, 8, 9))
_STATUS_BUCKETS = {0: 'wait', 1: 'running', 2: 'success', 7: 'fail', -1: 'other'}


def getScheduler():
    global _scheduler
    with _schedulerLock:
        if _scheduler is None or not _scheduler.running:
            scheduler = BackgroundScheduler()
            scheduler.start()
            _scheduler = scheduler
        return _scheduler


def isFileSizeAllowed(fileSize, minFileSize=None, maxFileSize=None):
    if minFileSize is not None and fileSize < minFileSize:
        return False
    if maxFileSize is not None and fileSize > maxFileSize:
        return False
    return True


class CopyLimiter:
    """A resizable, per-engine admission limit shared by all jobs."""

    def __init__(self, limit):
        self.limit = limit
        self.active = 0
        self.condition = threading.Condition()

    def configure(self, limit):
        with self.condition:
            self.limit = limit
            self.condition.notify_all()

    def tryAcquire(self):
        with self.condition:
            if self.active >= self.limit:
                return False
            self.active += 1
            return True

    def release(self):
        with self.condition:
            if self.active > 0:
                self.active -= 1
            self.condition.notify_all()


_copyLimiters = {}
_copyLimitersLock = threading.Lock()


def getCopyLimiter(openlistId, limit):
    with _copyLimitersLock:
        limiter = _copyLimiters.get(openlistId)
        if limiter is None:
            limiter = CopyLimiter(limit)
            _copyLimiters[openlistId] = limiter
        else:
            limiter.configure(limit)
        return limiter


class CopyItem:
    def __init__(self, srcPath, dstPath, fileName, fileSize, method, jobTask):
        self.jobTask = jobTask
        self.openlistClient = self.jobTask.openlistClient
        self.taskId = self.jobTask.taskId
        self.srcPath = srcPath
        self.dstPath = dstPath
        self.fileName = fileName
        self.fileSize = fileSize
        self.copyType = 0 if method < 2 else 2
        self.openlistTaskId = None
        self.status = 0
        self.progress = 0.0
        self.errMsg = None
        self.moveKey = None
        self.rapidUpload = 0
        self.createTime = int(time.time())
        self.doingKey = None
        self.canVerifyDelivery = False
        self.heldPermits = []

    def doByThread(self):
        try:
            doThread = threading.Thread(target=self.doIt)
            doThread.start()
        except Exception as exc:
            self.status = 7
            self.errMsg = 'Copy worker failed to start: ' + type(exc).__name__ + (': ' + str(exc) if str(exc) else '')
            for limiter in reversed(self.heldPermits):
                limiter.release()
            self.heldPermits.clear()
            self.endIt()
            return False
        return True

    def doIt(self):
        acquired = self.heldPermits
        try:
            if getattr(self.openlistClient, 'isBuiltin', False) is True:
                limiter = self.openlistClient.copyLimiterForPath(self.dstPath)
            else:
                limiter = getattr(self.jobTask, 'copyLimiter', None)
            if limiter is not None:
                while not self.jobTask.breakFlag:
                    if limiter.tryAcquire():
                        acquired.append(limiter)
                        break
                    time.sleep(0.2)
            if self.jobTask.breakFlag:
                self.status = 4
            else:
                if getattr(self.jobTask, 'firstSync', False) is None:
                    with self.jobTask.transferStartLock:
                        if self.jobTask.firstSync is None:
                            self.jobTask.firstSync = time.time()
                self.openlistTaskId = self.openlistClient.copyFile(self.srcPath, self.dstPath, self.fileName)
                if self.openlistTaskId is None:
                    self.status = 2
                elif self.status != 4:
                    self.checkAndGetStatus()
        except Exception as e:
            self.errMsg = str(e)
            self.status = 7
        finally:
            for limiter in reversed(acquired):
                limiter.release()
            self.endIt()

    def checkAndGetStatus(self):
        client = self.openlistClient
        builtin = getattr(client, 'isBuiltin', False) is True
        failures = 0
        while True:
            if self.jobTask.breakFlag:
                try:
                    client.copyTaskCancel(self.openlistTaskId)
                    if builtin:
                        # A canceled driver may be stuck in a non-interruptible write.
                        # Bound the wait, and quarantine its engine lease if it remains live.
                        client.waitTask(self.openlistTaskId, _BUILTIN_CANCEL_WAIT_TIMEOUT)
                    for attempt in range(3):
                        info = client.taskInfo(self.openlistTaskId)
                        if info['state'] in (2, 4, 7):
                            break
                        if builtin:
                            if client.quarantineIfRunning(self.openlistTaskId, self.heldPermits):
                                raise RuntimeError(G('sync_cancel_unconfirmed'))
                            continue  # Completion won the race; consume its terminal state.
                        if attempt < 2:
                            time.sleep(0.5)
                    else:
                        raise RuntimeError(G('sync_cancel_unconfirmed'))
                except Exception as exc:
                    self.jobTask.cancelUnconfirmed = True
                    self.status, self.errMsg = 7, str(exc)
                    return
            else:
                delay = 0.61 if time.time() - self.jobTask.lastWatching < 3 else 2.93
                if builtin:
                    client.waitTask(self.openlistTaskId, delay)
                else:
                    time.sleep(delay)
                try:
                    info = client.taskInfo(self.openlistTaskId)
                    failures = 0
                except Exception as exc:
                    failures += 1
                    if failures < 3 and not isinstance(exc, FileNotFoundError):
                        continue
                    # An unavailable status endpoint is not a confirmed terminal task.
                    self.status, self.errMsg = 7, str(exc)
                    return
            self.status = info['state']
            self.progress = info.get('progress')
            self.errMsg = info.get('error') or None
            self.rapidUpload = int(builtin and self.status == 2 and info.get('rapidUpload') is True)
            if getattr(self, 'originalItemId', None) is not None and self.status not in (2, 4, 7):
                if getattr(self, '_reportedProgress', None) != self.progress:
                    jobMapper.retryProgress(self.originalItemId, self.taskId, self.progress)
                    self._reportedProgress = self.progress
            if self.status in (2, 4, 7):
                if (self.status == 7 and self.canVerifyDelivery and not builtin
                        and not self.jobTask.breakFlag and not self.jobTask.scanFailed):
                    self.verifyDelivered()
                try:
                    client.copyTaskDelete(self.openlistTaskId)
                except Exception:
                    pass
                return

    def verifyDelivered(self):
        """Reconcile a terminal engine error only against a proven pre-copy mismatch."""
        try:
            detail = self.openlistClient.fileListDetailApi(self.dstPath, 0, self.jobTask.job['scanIntervalT']).get(self.fileName)
            relative = posixpath.relpath(posixpath.join(self.srcPath, self.fileName), self.jobTask.job['srcPath'])
            source = self.jobTask.sourceSnapshot[relative]
            if (detail and detail.get('is_dir') is False and detail.get('size') == self.fileSize
                    and not contentHashesDiffer(source, detail)):
                self.errMsg = G('sync_delivery_verified').format(self.errMsg or '')
                self.status, self.progress = 2, 100
        except Exception:
            return  # Preserve the original failure if the fresh listing cannot verify delivery.

    def endIt(self):
        original = getattr(self, 'originalItemId', None)
        try:
            if self.copyType == 2 and self.moveKey is not None:
                self.jobTask.recordMoveCopy(self.moveKey, self.dstPath, self.status, self.errMsg, self.srcPath,
                                            self.fileName, self.fileSize, self.openlistTaskId, self.createTime,
                                            getattr(self, 'rapidUpload', 0))
            else:
                self.jobTask.copyHook(self.srcPath, self.dstPath, self.fileName, self.fileSize, self.openlistTaskId,
                                      self.status, errMsg=self.errMsg, copyType=self.copyType, createTime=self.createTime,
                                      rapidUpload=getattr(self, 'rapidUpload', 0), originalItemId=original)
            if self.status == 2:
                checkpoint = getattr(self.jobTask, 'checkpointSourceFile', None)
                if checkpoint is not None:
                    checkpoint(self.srcPath, self.dstPath, self.fileName)
        finally:
            self.jobTask.doing.pop(self.doingKey, None)
            if original is not None:
                with self.jobTask.retryQueueLock:
                    self.jobTask.retryOutstanding -= 1
                    self.jobTask.retryQueueLock.notify_all()


class JobTask:
    def __init__(self, taskId, vm, retryItems=None):
        """
        作业任务类
        :param taskId: 任务id
        :param vm: 作业上下文
        """
        self.taskId = taskId
        self.jobClient = vm
        self.job = self.jobClient.job
        try:
            maxCopy = int(getConfig()['server'].get('max_copy', 5))
        except (TypeError, ValueError, KeyError):
            maxCopy = 5
        self.maxCopy = min(100, max(1, maxCopy))
        self.copyLimiter = None
        self.transferLimiters = ()
        self.transferStartLock = threading.Lock()
        self.createTime = time.time()
        # 已完成（包含成功或者失败）
        self.startedAt = time.monotonic()
        self.timedOut = False
        self.finish = []
        # 已经提交到openlist的任务
        self.doing = {}
        # 等待提交到openlist的任务
        self.waiting = deque()
        self.queueSpace = threading.Condition()
        # 上次查看详情的时间戳，低于3秒表示正在看，在看则快速检查状态，否则低速检查以节约开销
        self.lastWatching = 0.0
        # 队列序号，用作复制任务的doingKey
        self.queueNum = 0
        # sync全部任务加入队列标识
        self.scanFinish = False
        self.pendingTargetDeletes = []
        self.moveGroups = {}
        self.moveLock = threading.RLock()
        self.moveScanMetadata = {}
        self.targetScanMetadata = {}
        self.deliveryBaselines = set()
        # 首个文件开始同步时间
        self.firstSync = None
        # 手动中止标识
        self.breakFlag = False
        self.scanFailed = False
        self.sourceScanAttempted = False
        self.sourceScanFailed = False
        self.sourceSnapshot = {}
        self.sourceSnapshotIdentity = None
        self.fullCompare = True
        self.movedSourcePaths = set()
        self.previousSourceSnapshot = None
        self.deliveredSourceFiles = {}
        self.deliveredLock = threading.RLock()
        self.retryItems = list(retryItems) if retryItems is not None else None
        self.isRetry = retryItems is not None
        self.retryQueueLock = threading.Condition()
        self.retryOutstanding = 0
        self.preparingRetryId = None  # Set only by the scanner; copy workers carry their own ID.
        self.retryMoveOrigins = {}
        self.retryMoveResults = {}
        self.retryQueueClosed = False
        self.retryItemIds = {item.get('id') for item in self.retryItems or []}
        self.retryOriginRows = {row['id']: row for row in self.retryItems or []}
        self.retryMoveKeys = set()
        self.retryStartedAt = None
        self.retryFinishedAt = None
        self.scanFinishedAt = None
        syncTarget = self.retrySync if self.isRetry else self.sync
        self.scanThread = threading.Thread(target=syncTarget)
        self.openlistClient, self.engineLease = engineService.acquireJobView(
            self.job['openlistId'], openlistService.getClientById)
        try:
            if getattr(self.openlistClient, 'isBuiltin', False) is True:
                self.transferLimiters = tuple({self.openlistClient.copyLimiterForPath(path)
                                              for path in (self.job.get('dstPath') or '').split(':') if path})
            elif isinstance(self.openlistClient, engineService.OpenListClient):
                self.copyLimiter = engineService.getCopyLimiter(self.job['openlistId'])
                self.transferLimiters = (self.copyLimiter,)
            else:
                self.copyLimiter = getCopyLimiter(self.job['openlistId'], self.maxCopy)
            self.jobClient.currentJobTask = self
            self.scanThread.start()
            threading.Thread(target=self.taskSubmit).start()
        except Exception:
            if self.scanThread.is_alive():
                self.requestBreak()
                self.scanThread.join()
            engineService.releaseJobView(self.engineLease)
            raise

    def getCurrent(self):
        return self._readCurrent(None)

    def getCurrentByStatus(self, status, pageNum=None, pageSize=None):
        if pageNum is None or pageSize is None:
            return self._readCurrent(status)
        pageNum = max(1, int(pageNum))
        pageSize = max(1, int(pageSize))
        return self._readCurrentPage(int(status), (pageNum - 1) * pageSize, pageSize)

    def _readCurrentPage(self, requested, start, pageSize):
        """Collect only a bounded window for a status detail request."""
        limit = start + pageSize
        groups = {}
        order = []
        count = 0
        sequence = 0

        def add(group, row):
            nonlocal count, sequence
            count += 1
            if group not in groups:
                groups[group] = []
                order.append(group)
            sequence += 1
            key = (row.get('createTime') or 0, sequence)
            heap = groups[group]
            entry = (-key[0], -key[1], row)
            if len(heap) < limit:
                heapq.heappush(heap, entry)
            elif (key[0], key[1]) < (-heap[0][0], -heap[0][1]):
                heapq.heapreplace(heap, entry)

        def match(status):
            return -1 if status in _OTHER_STATUSES else status

        def add_copy(item):
            status = item.status
            if match(status) != requested:
                return
            add(status if requested == -1 else requested, {
                'srcPath': item.srcPath, 'dstPath': item.dstPath, 'isPath': 0,
                'fileName': item.fileName, 'fileSize': item.fileSize, 'status': status,
                'type': item.copyType, 'progress': item.progress, 'errMsg': item.errMsg,
                'rapidUpload': getattr(item, 'rapidUpload', 0),
                'originalItemId': getattr(item, 'originalItemId', None),
                'createTime': item.createTime,
            })

        for item in self.waiting.copy():
            add_copy(item)
        if self.isRetry and requested == 0:
            with self.retryQueueLock:
                for item in self.retryItems:
                    add(0, {
                        'srcPath': item.get('srcPath'), 'dstPath': item.get('dstPath'), 'isPath': 0,
                        'fileName': item.get('fileName'), 'fileSize': item.get('fileSize'), 'status': 0,
                        'type': item.get('type', 0), 'progress': 0, 'errMsg': None,
                        'createTime': item.get('createTime') or self.createTime,
                        'originalItemId': item.get('id'), 'rapidUpload': 0,
                    })
        for item in list(self.doing.values()):
            add_copy(item)
        if requested == -1:
            for item in self.finish:
                status = item['status']
                if match(status) == -1:
                    add(status, item)
        else:
            for item in self.finish:
                if match(item['status']) == requested:
                    add(item['status'] if requested == -1 else requested, item)

        rows = []
        for group in order:
            rows.extend(entry[2] for entry in sorted(groups[group], key=lambda entry: (-entry[0], -entry[1])))
        return {'dataList': rows[start:start + pageSize], 'count': count}

    def _readCurrent(self, requested):
        """Only materialize rows returned to this caller, never cache them on the run."""
        now = self.lastWatching = time.time()
        num = dict.fromkeys(_STATUS_BUCKETS.values(), 0)
        size = num.copy()
        rapidBytes = 0
        groups = defaultdict(list)

        def include(status, fileSize, operation, rapid=False):
            nonlocal rapidBytes
            group = -1 if status in _OTHER_STATUSES else status
            if requested is not None:
                return group == requested
            bucket = _STATUS_BUCKETS.get(group)
            if bucket is not None:
                num[bucket] += 1
                if operation != 1:
                    size[bucket] += fileSize or 0
            if status == 2 and rapid:
                rapidBytes += fileSize or 0
            return status == 1

        def collectCopies(items):
            for item in items:
                status = item.status
                rapid = getattr(item, 'rapidUpload', 0)
                if include(status, item.fileSize, item.copyType, rapid):
                    groups[status].append({
                        'srcPath': item.srcPath, 'dstPath': item.dstPath, 'isPath': 0,
                        'fileName': item.fileName, 'fileSize': item.fileSize, 'status': status,
                        'type': item.copyType, 'progress': item.progress, 'errMsg': item.errMsg,
                        'rapidUpload': rapid, 'originalItemId': getattr(item, 'originalItemId', None),
                        'createTime': item.createTime,
                    })

        collectCopies(self.waiting.copy())
        if self.isRetry and requested in (None, 0):
            with self.retryQueueLock:
                for item in self.retryItems:
                    if include(0, item.get('fileSize'), item.get('type', 0)):
                        groups[0].append({
                            'srcPath': item.get('srcPath'), 'dstPath': item.get('dstPath'), 'isPath': 0,
                            'fileName': item.get('fileName'), 'fileSize': item.get('fileSize'),
                            'status': 0, 'type': item.get('type', 0), 'progress': 0,
                            'errMsg': None, 'createTime': item.get('createTime') or self.createTime,
                            'originalItemId': item.get('id'), 'rapidUpload': 0,
                        })
        collectCopies(list(self.doing.values()))
        for item in self.finish:
            if include(item['status'], item['fileSize'], item['type'], item.get('rapidUpload')):
                groups[item['status']].append(item)

        # The legacy 'other' list groups by original status, in first-seen order.
        for rows in groups.values():
            rows.sort(key=lambda row: row['createTime'])
        if requested is not None:
            if requested == -1:
                return [row for rows in groups.values() for row in rows]
            return groups.get(requested, [])
        return {
            'scanFinish': self.scanFinish, 'doingTask': groups.get(1, []),
            'createTime': int(self.createTime), 'duration': int(now - self.createTime),
            'firstSync': int(self.firstSync) if self.firstSync is not None else None,
            'rapidUploadSize': rapidBytes,
            'transferDuration': max(0.0, now - self.firstSync) if self.firstSync is not None else 0.0,
            'fileRetry': self.isRetry, 'num': num, 'size': size,
        }

    def taskSubmit(self):
        try:
            self._submitQueue()
        except Exception as exc:
            self.requestBreak()
            self.scanFailed = True
            self.copyHook(None, None, None, None, status=7, errMsg=str(exc), isPath=1)
        self._finishTask()

    def _submitQueue(self):
        """
        队列检验与提交
        :return:
        """
        while True:
            self.checkTimeout()
            if self.breakFlag:
                break
            time.sleep(0.5)
            if self.scanFinish and not self.waiting and not self.doing:
                break
            maxWorkers = sum(limiter.limit for limiter in self.transferLimiters) if self.transferLimiters else self.maxCopy
            while self.waiting and len(self.doing) < min(100, maxWorkers):
                self.checkTimeout()
                if self.breakFlag:
                    break
                with self.queueSpace:
                    item = self.waiting.popleft()
                    self.queueSpace.notify()
                self.queueNum += 1
                item.doingKey = self.queueNum
                self.doing[self.queueNum] = item
                item.doByThread()

    def _finishTask(self):
        self.scanThread.join()
        while self.doing:
            time.sleep(.1)
        try:
            if self.breakFlag:
                while self.waiting:
                    item = self.waiting.pop()
                    item.status, item.errMsg = 4, 'Canceled before transfer.'
                    item.endIt()
                self._abortMoveGroups()
            else:
                self.finalizeMoves()
            self.finishMirrorDeletes()
            self.commitSourceSnapshot()
            if self.isRetry:
                recorded = {row.get('originalItemId') for row in self.finish} | self.retryMoveResults.keys()
                for oid in self.retryOriginRows.keys() - recorded:
                    self.recordRetryFailure(self.retryOriginRows[oid], 'Retry stopped before a verified result.')
                jobMapper.addJobTaskItemMany(self.finish, self.taskId, self.retryMoveResults)
            else:
                jobMapper.addJobTaskItemMany(self.finish)
            self.updateTaskStatus()
        except Exception as exc:
            logging.getLogger().exception('job task finalization failed')
            if self.isRetry:
                jobMapper.failRetryRun(self.taskId, str(exc))
            jobMapper.markTaskTerminal(self.taskId, 6, str(exc))
        finally:
            timer = getattr(self, 'timeoutTimer', None)
            if timer is not None:
                timer.cancel()
            engineService.releaseJobView(getattr(self, 'engineLease', None))
            self.jobClient.finishRun(self)

    def copyHook(self, srcPath, dstPath, name, size, openlistTaskId=None, status=0, errMsg=None, isPath=0,
                 copyType=0, createTime=None, rapidUpload=0, originalItemId=None):
        """
        复制文件回调
        :param srcPath: 来源目录
        :param dstPath: 目标目录
        :param name: 文件名
        :param size: 文件大小
        :param openlistTaskId: openlist任务id
        :param status: 0-等待中，1-运行中，2-成功，3-取消中，4-已取消，5-出错（将重试），6-失败中，
                        7-已失败，8-等待重试中，9-等待重试回调执行中，10-目录扫描失败，11-目录创建失败
        :param errMsg: 错误信息
        :param isPath: 是否是目录，0-文件，1-目录
        :param copyType: 0-复制，2-移动
        :param createTime:
        """
        self.finish.append({
            'taskId': self.taskId,
            'srcPath': srcPath,
            'dstPath': dstPath,
            'isPath': isPath,
            'fileName': name,
            'fileSize': size,
            'type': copyType,
            'openlistTaskId': openlistTaskId,
            'originalItemId': originalItemId,
            'status': status,
            'errMsg': errMsg,
            'rapidUpload': 1 if (rapidUpload is True or rapidUpload == 1) and status == 2 and not isPath and copyType in (0, 2) else 0,
            'createTime': int(time.time()) if createTime is None else createTime
        })

    def delHook(self, dstPath, name, size, status=2, errMsg=None, isPath=0, createTime=None, deleteFingerprint=None, originalItemId=None):
        """
        删除文件回调
        :param dstPath: 目标目录
        :param name: 文件名
        :param size: 文件大小
        :param status: 2-成功、7-失败
        :param errMsg: 错误信息
        :param isPath: 是否是目录，0-文件，1-目录
        :param createTime: 创建时间
        """
        self.finish.append({
            'taskId': self.taskId,
            'srcPath': None,
            'dstPath': dstPath,
            'isPath': isPath,
            'fileName': name,
            'fileSize': size,
            'type': 1,
            'openlistTaskId': None,
            'deleteFingerprint': deleteFingerprint if status == 7 else None,
            'originalItemId': originalItemId,
            'status': status,
            'errMsg': errMsg,
            'createTime': int(time.time()) if createTime is None else createTime
        })


    @classmethod
    def validateVirtualPaths(cls, srcPath, dstPaths, overlaps=None):
        """Reject same or ancestor/descendant source and destination roots."""
        source = cls._normalizedVirtualRoot(srcPath)
        targets = [cls._normalizedVirtualRoot(path) for path in dstPaths]
        if not targets:
            raise Exception('at least one destination path is required')
        for target in targets:
            if cls._directoriesOverlap(source, target) or (overlaps and overlaps(source, target)):
                raise Exception('source and destination paths overlap')
        for index, left in enumerate(targets):
            for right in targets[index + 1:]:
                if cls._directoriesOverlap(left, right) or (overlaps and overlaps(left, right)):
                    raise Exception('destination paths overlap')
        return source, targets

    def validateJobPaths(self, source, targets):
        client = getattr(self, 'openlistClient', None)
        if getattr(client, 'isBuiltin', False) is True:
            overlaps = client.movePathsOverlap if self.job.get('method') == 2 else client.pathsOverlap
        else:
            overlaps = lambda a, b: self._directoriesOverlap(a.casefold(), b.casefold())
        return self.validateVirtualPaths(source, targets, overlaps)

    def retrySync(self):
        """Retry selected failed files without changing their original history rows."""
        reason = 'Retry interrupted.'
        try:
            srcRoot = self._normalizedVirtualRoot(self.job.get('srcPath'))
            dstRoots = [root.strip() for root in (self.job.get('dstPath') or '').split(':') if root.strip()]
            srcRoot, dstRoots = self.validateJobPaths(srcRoot, dstRoots)
            globalExclude = configService.getGlobalExclude()
            rules = [item.strip() for item in (globalExclude or '').split(':') if item.strip()]
            rules.extend(item.strip() for item in (self.job.get('exclude') or '').split(':') if item.strip())
            spec = PathSpec.from_lines(GitWildMatchPattern, rules) if rules else None
            self.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(self.job, globalExclude)
            while True:
                with self.retryQueueLock:
                    self.retryQueueLock.wait_for(lambda: self.breakFlag or self.retryItems or not self.retryOutstanding)
                    if self.breakFlag or not self.retryItems:
                        self.retryQueueClosed = True
                        break
                    item = self.retryItems.pop(0)
                self.retryStartedAt = self.retryStartedAt or time.time()
                self.preparingRetryId = item['id']
                try:
                    jobMapper.retryProgress(item['id'], self.taskId, 0)
                    self.retryOneItem(item, srcRoot, dstRoots, spec)
                except Exception as exc:
                    self.recordRetryFailure(item, exc)
                finally:
                    self.preparingRetryId = None
            reason = 'Retry canceled before this item started.'
        except Exception as exc:
            self.scanFailed = True
            reason = str(exc)
        finally:
            with self.retryQueueLock:
                self.retryQueueClosed = True
                pending, self.retryItems = self.retryItems, []
                self.retryQueueLock.notify_all()
            try:
                for item in pending:
                    self.recordRetryFailure(item, reason)
            finally:
                self.retryFinishedAt = self.scanFinishedAt = time.time()
                self.scanFinish = True

    def enqueueRetryItems(self, items):
        """Append eligible original failures until the retry run atomically closes."""
        with self.retryQueueLock:
            if self.retryQueueClosed or self.breakFlag:
                return None
            candidates = [item for item in items if item['id'] not in self.retryItemIds]
            if not candidates:
                return 0
            _, added = jobMapper.claimRetryItems(self.job['id'], candidates, self.taskId)
            self.retryItemIds.update(item['id'] for item in added)
            self.retryItems.extend(added)
            self.retryOriginRows.update((row['id'], row) for row in added)
            self.retryQueueLock.notify_all()
            return len(added)

    def recordRetryFailure(self, item, error):
        operation = int(item.get('type', 0))
        message = str(error)
        if operation == 1:
            self.delHook(item.get('dstPath'), item.get('fileName'), item.get('fileSize'),
                         status=7, errMsg=message, originalItemId=item.get('id'), deleteFingerprint=item.get('deleteFingerprint'))
        else:
            self.copyHook(item.get('srcPath'), item.get('dstPath'), item.get('fileName'),
                          item.get('fileSize'), status=7, errMsg=message, copyType=operation, originalItemId=item.get('id'))

    @staticmethod
    def _retryPathExcluded(spec, relative):
        if spec is None:
            return False
        parts = relative.split('/')
        if spec.match_file(relative):
            return True
        return any(spec.match_file('/'.join(parts[:index]) + '/')
                   for index in range(1, len(parts)))

    def deleteFileFingerprint(self, detail):
        if (not isinstance(detail, dict) or detail.get('is_dir') is not False
                or type(detail.get('size')) is not int or detail['size'] < 0 or self.sourceSnapshotIdentity is None):
            return None
        evidence = contentHashes(detail)
        if not evidence and getattr(self.openlistClient, 'isBuiltin', False) is True:
            marker = detail.get('fingerprint')
            if isinstance(marker, str) and marker.strip():
                evidence = {'version': marker}
        if evidence:
            return json.dumps([self.sourceSnapshotIdentity, detail['size'], evidence], sort_keys=True, separators=(',', ':'))
        return None

    def retryOneItem(self, item, srcRoot, dstRoots, spec):
        operation = int(item.get('type', 0))
        name = item.get('fileName')
        if operation not in (0, 1, 2) or not isinstance(name, str) or not name.strip():
            raise ValueError('Retry item is invalid.')
        if name in ('.', '..') or '/' in name or '\\' in name or any(ord(c) < 32 for c in name):
            raise ValueError('Retry file name is unsafe.')
        if operation == 1:
            if self.job.get('method') != 1:
                raise ValueError('Delete retry is allowed only for full-sync jobs.')
            dstDir = self._normalizedVirtualRoot(item.get('dstPath'))
            matchingRoots = [root for root in dstRoots if dstDir.startswith(self._normalizedVirtualRoot(root))]
            if len(matchingRoots) != 1:
                raise ValueError('Retry target is outside the configured destination roots.')
            relative = (dstDir[len(self._normalizedVirtualRoot(matchingRoots[0])):] + name).strip('/')
            if not relative or self._retryPathExcluded(spec, relative):
                raise ValueError('Retry item is excluded by the current rules.')
            sourceEntries = self.openlistClient.fileListApi(srcRoot, 0, 0, spec, srcRoot)
            if not sourceEntries:
                raise ValueError('Source root is empty; target deletion was skipped.')
            try:
                self.openlistClient.fileInfo(srcRoot + relative)
            except FileNotFoundError:
                pass
            else:
                raise ValueError('Source file exists or the path is a directory; target deletion was skipped.')
            if spec:
                self.checkRetryDestination(matchingRoots[0], relative, spec)
            targetEntries = self.openlistClient.fileListDetailApi(dstDir, 0, 0, None, dstDir)
            if name + '/' in targetEntries:
                raise ValueError('The failed delete now refers to a directory; target was preserved.')
            target = targetEntries.get(name)
            if target is None:
                self.delHook(dstDir, name, item.get('fileSize'), originalItemId=item.get('id'))
                return
            baseline = item.get('deleteFingerprint')
            if (getattr(self, 'isRetry', False) and baseline
                    and not jobMapper.currentDeleteBaseline(item['id'], self.taskId, baseline)):
                baseline = None  # Mounts may have changed between DB admission and acquiring the engine view.
            if (not baseline or self.deleteFileFingerprint(target) != baseline
                    or item.get('fileSize') != target.get('size') or not self.fileSizeAllowed(target['size'])):
                raise ValueError('Target file version cannot be verified; target deletion was skipped.')
            self.targetScanMetadata[(dstDir, name)] = target
            self.delFile(dstDir, name, target.get('size'))
            return

        if (operation == 2) != (self.job.get('method') == 2):
            raise ValueError('Retry operation no longer matches the job mode.')
        srcDir = self._normalizedVirtualRoot(item.get('srcPath'))
        if not srcDir.startswith(srcRoot):
            raise ValueError('Retry source is outside the configured source root.')
        relative = (srcDir[len(srcRoot):].strip('/') + '/' + name).strip('/')
        if not relative or self._retryPathExcluded(spec, relative):
            raise ValueError('Retry item is excluded by the current rules.')
        detail = self.openlistClient.fileInfo(srcDir + name)
        if (not isinstance(detail, dict) or detail.get('is_dir') is not False or type(detail.get('size')) is not int
                or detail['size'] < 0 or not self.fileSizeAllowed(detail['size'])):
            raise ValueError('Retry source is missing, is a directory, or violates the file-size filter.')
        size = detail['size']
        fingerprint = self._snapshotFingerprint(detail)
        entry = {'path': relative, 'isDir': 0, 'size': size}
        if fingerprint is not None:
            entry['fingerprint'] = fingerprint
        self.sourceSnapshot[relative] = entry
        if operation == 2:
            moveKey = self._moveGroupKey(srcDir, name)
            retryMoveKeys = getattr(self, 'retryMoveKeys', set())
            self.retryMoveKeys = retryMoveKeys
            if item.get('id') is not None:
                self.retryMoveOrigins.setdefault(moveKey, {})[item['id']] = self._normalizedVirtualRoot(item.get('dstPath'))
            if moveKey in retryMoveKeys:
                return
            if spec or self.hasFileSizeFilter():
                for root in dstRoots:
                    self.checkRetryDestination(root, relative, spec)
            retryMoveKeys.add(moveKey)
            self.moveScanMetadata[moveKey] = detail
            for root in dstRoots:
                dstDir, _ = self.entryLocation(root, relative)
                self.copyFile(srcDir, dstDir, name, size)
        else:
            dstDir = self._normalizedVirtualRoot(item.get('dstPath'))
            expected = {self.entryLocation(root, relative)[0] for root in dstRoots}
            if dstDir not in expected:
                raise ValueError('Retry target is outside the expected destination path.')
            if spec or self.hasFileSizeFilter():
                root = next(root for root in dstRoots if self.entryLocation(root, relative)[0] == dstDir)
                self.checkRetryDestination(root, relative, spec)
            self.copyFile(srcDir, dstDir, name, size)

    def sync(self):
        """Synchronize either by the legacy full scan or from a validated source snapshot."""
        srcPath = self.job['srcPath']
        try:
            srcPath = self._normalizedVirtualRoot(srcPath)
            globalExclude = configService.getGlobalExclude()
            excludeRules = [rule.strip() for rules in (globalExclude, self.job.get('exclude'))
                            for rule in (rules or '').split(':') if rule.strip()]
            spec = PathSpec.from_lines(GitWildMatchPattern, excludeRules) if excludeRules else None
            dstPathList = [path for path in self.job['dstPath'].split(':') if path.strip()]
            srcPath, dstPathList = self.validateJobPaths(srcPath, dstPathList)
            self.sourceSnapshotIdentity = jobMapper.sourceSnapshotIdentity(self.job, globalExclude)
            self.mirrorSpec = spec
            stored = jobMapper.getSourceSnapshot(self.job['id'])
            meta = stored['meta']
            identityMatches = meta.get('identity') == jobMapper._source_snapshot_identity_json(
                self.sourceSnapshotIdentity)
            initialized = meta.get('initialized') == 1 and identityMatches
            self.previousSourceSnapshot = ({item['path']: item for item in stored['entries']}
                                           if initialized else None)
            del stored
            incremental = (self.job.get('sourceMode', 0) == 1 and initialized
                           and not self.fullScanDue(meta))
            self.fullCompare = not incremental
            self.pendingMirrorWrites = [] if self.job['method'] in (1, 2) or spec else None
            self.retainedTargets = set()
            if incremental:
                if self.scanSourceTree(srcPath, spec, srcPath):
                    self.syncFromSourceSnapshot(self.previousSourceSnapshot, dstPathList)
            else:
                for index, dstPath in enumerate(dstPathList):
                    if self.breakFlag or self.scanFailed:
                        break
                    self.syncWithHave(srcPath, dstPath, spec, srcPath, dstPath, index == 0)
            if self.pendingMirrorWrites is not None and not self.breakFlag and not self.scanFailed:
                self.applyMirrorPlan()
        except Exception as exc:
            self.scanFailed = True
            self.sourceScanFailed = True
            logger = logging.getLogger()
            logger.exception(exc)
            self.copyHook(srcPath, None, None, None, status=7, errMsg=str(exc), isPath=1)
        finally:
            self.previousSourceSnapshot = None
            self.scanFinishedAt = time.time()
            self.scanFinish = True

    @staticmethod
    def _normalizedVirtualRoot(path):
        value = str(path or '').replace('\\', '/')
        if '..' in value.split('/') or any(ord(c) < 32 for c in value):
            raise ValueError('unsafe virtual path')
        normalized = posixpath.normpath('/' + value.lstrip('/'))
        return normalized.rstrip('/') + '/'

    @classmethod
    def _normalizedVirtualPath(cls, path):
        return posixpath.normpath(str(path or '').replace('\\', '/'))

    @staticmethod
    def fullScanDue(meta):
        try:
            days = float(getConfig()['server'].get('source_full_scan_days', 15))
            if not math.isfinite(days) or days < 0:
                days = 15
        except (TypeError, ValueError, OverflowError, KeyError):
            days = 15
        if days <= 0:
            return False
        lastFullScan = meta.get('fullScanTime')
        return not lastFullScan or time.time() - float(lastFullScan) >= days * 86400

    def protectEmptySource(self, srcPath, dstPath):
        self.scanFailed = True
        self.sourceScanFailed = True
        message = 'Full sync cleanup skipped: source tree became empty while the previous snapshot was non-empty.'
        self.copyHook(srcPath, dstPath, None, None, status=7, errMsg=message, isPath=1)

    def scanSourceTree(self, path, spec, rootPath):
        """Fully scan source only; failures or cancellation invalidate this candidate snapshot."""
        if self.breakFlag:
            self.sourceScanFailed = True
            self.scanFailed = True
            return False
        try:
            entries = self.listDir(path, True, spec, rootPath, isSrc=True)
        except Exception:
            self.sourceScanFailed = True
            self.scanFailed = True
            return False
        children = [name for name in entries if name.endswith('/')]
        del entries
        for childName in children:
            child = self._normalizedVirtualRoot(path) + childName
            if not self.scanSourceTree(child, spec, rootPath):
                self.sourceScanFailed = True
                self.scanFailed = True
                return False
        if self.breakFlag:
            self.sourceScanFailed = True
            self.scanFailed = True
            return False
        return not self.sourceScanFailed

    @staticmethod
    def _relativeDirectory(path, rootPath):
        root = JobTask._normalizedVirtualRoot(rootPath)
        current = JobTask._normalizedVirtualRoot(path)
        return current[len(root):].strip('/') if current.startswith(root) else ''

    @staticmethod
    def _sourceEntryChanged(previous, current):
        if previous is None:
            return True
        if bool(previous.get('isDir')) != bool(current.get('isDir')):
            return True
        if current.get('isDir'):
            return False
        if previous.get('size') != current.get('size'):
            return True
        return previous.get('fingerprint') != current.get('fingerprint')

    @staticmethod
    def entryLocation(rootPath, relativePath):
        root = JobTask._normalizedVirtualRoot(rootPath)
        parent, name = posixpath.split(relativePath)
        return root + (parent.rstrip('/') + '/' if parent else ''), name

    def syncFromSourceSnapshot(self, previous, dstPathList):
        current = self.sourceSnapshot
        if (self.job.get('method') == 1 and previous and not current):
            self.protectEmptySource(self._normalizedVirtualRoot(self.job['srcPath']),
                                    ':'.join(dstPathList))
            return

        changedFiles = [entry for path, entry in current.items()
                        if not entry['isDir'] and self.fileSizeAllowed(entry['size'])
                        and self._sourceEntryChanged(previous.get(path), entry)]
        newDirectories = [entry for path, entry in current.items()
                          if entry['isDir'] and (path not in previous or not previous[path]['isDir'])]
        removedEntries = [entry for path, entry in previous.items()
                          if path not in current or bool(current[path]['isDir']) != bool(entry['isDir'])]
        protected = {path.casefold() for path, entry in current.items()
                     if not entry['isDir'] and not self.fileSizeAllowed(entry['size'])}

        for dstRoot in dstPathList:
            if self.breakFlag or self.scanFailed:
                return
            if self.job['method'] == 1:
                self.planSnapshotDeletes(dstRoot, removedEntries, protected)
                if self.breakFlag or self.scanFailed:
                    return
            elif self.job['method'] == 2:
                self.registerUnchangedMoveEntries(dstRoot, previous, current)
            failedDirectories = []
            for entry in sorted(newDirectories, key=lambda item: (item['path'].count('/'), item['path'])):
                if self.breakFlag:
                    return
                if any(self._pathWithin(entry['path'], prefix) for prefix in failedDirectories):
                    continue
                dstDir = self._normalizedVirtualRoot(dstRoot) + entry['path'] + '/'
                if self.pendingMirrorWrites is not None:
                    srcDir = self._normalizedVirtualRoot(self.job['srcPath']) + entry['path'] + '/'
                    self.pendingMirrorWrites.append((srcDir, dstDir, None, None))
                    continue
                try:
                    self.openlistClient.mkdir(dstDir, self.job['scanIntervalT'])
                except Exception as exc:
                    failedDirectories.append(entry['path'])
                    self.copyHook(dstDir, dstDir, None, None, status=7, errMsg=str(exc), isPath=1)
                    continue
                self.copyHook(self._normalizedVirtualRoot(self.job['srcPath']) + entry['path'] + '/',
                              dstDir, None, None, status=2, isPath=1)
            for entry in changedFiles:
                if self.breakFlag:
                    return
                if any(self._pathWithin(entry['path'], prefix) for prefix in failedDirectories):
                    continue
                dstDir, fileName = self.entryLocation(dstRoot, entry['path'])
                srcDir, _ = self.entryLocation(self.job['srcPath'], entry['path'])
                self.copyFile(srcDir, dstDir, fileName, entry['size'])

    @staticmethod
    def _pathWithin(path, prefix):
        return path == prefix or path.startswith(prefix + '/')

    def registerUnchangedMoveEntries(self, dstRoot, previous, current):
        for path, entry in current.items():
            if (self.breakFlag or entry['isDir'] or not self.fileSizeAllowed(entry['size'])
                    or self._sourceEntryChanged(previous.get(path), entry)):
                continue
            srcDir, fileName = self.entryLocation(self.job['srcPath'], path)
            dstDir, _ = self.entryLocation(dstRoot, path)
            try:
                targetInfo = self.openlistClient.fileInfo(dstDir + fileName)
                targetOk = self._moveTargetMatchesSource(targetInfo, entry)
            except Exception:
                targetOk = False
            if targetOk:
                key, isNew = self._registerMoveTarget(srcDir, dstDir, fileName, entry['size'])
                if not isNew:
                    continue
                self.recordMoveCopy(key, dstDir, 2, None, srcDir, fileName, entry['size'], None, int(time.time()))
            else:
                self.copyFile(srcDir, dstDir, fileName, entry['size'])

    def _moveTargetMatchesSource(self, target, entry):
        if not isinstance(target, dict) or target.get('is_dir') or target.get('size') != entry['size']:
            return False
        sourceDetail = self.moveScanMetadata.get(self._moveGroupKey(
            self.entryLocation(self.job['srcPath'], entry['path'])[0],
            posixpath.basename(entry['path'])))
        if not sourceDetail:
            return False
        sourceHashes = self._moveHashes(sourceDetail)
        targetHashes = self._moveHashes(target)
        common = set(sourceHashes) & set(targetHashes)
        return bool(common) and all(sourceHashes[key] == targetHashes[key] for key in common)

    def planSnapshotDeletes(self, dstRoot, removedEntries, protected):
        """Walk only tracked branches. A missing or retyped ancestor is not ours to clean."""
        byParent = {}
        branches = set()
        for entry in removedEntries:
            parent, name = posixpath.split(entry['path'])
            byParent.setdefault(parent, {})[name] = entry
            while parent and parent not in branches:
                branches.add(parent)
                parent = posixpath.dirname(parent)
        if not byParent:
            return
        directoryRemovals = []
        def visit(relative):
            if self.breakFlag or self.scanFailed:
                return
            directory = self._normalizedVirtualRoot(posixpath.join(dstRoot, relative))
            target = self.listDir(directory, True, None, dstRoot, isSrc=False, forceRefresh=True)
            target = self.filterMirrorTarget(directory, dstRoot, target, self.mirrorSpec)
            tracked = byParent.get(relative, {})
            for name, size in target.items():
                child = posixpath.join(relative, name.rstrip('/'))
                if child.casefold() in protected:
                    continue
                old = tracked.get(name.rstrip('/'))
                if name.endswith('/'):
                    if child in branches:
                        visit(child)
                    if old and old['isDir']:
                        directoryRemovals.append((directory, name, None))
                elif old and not old['isDir']:
                    if self.fileSizeAllowed(old['size']) and self.fileSizeAllowed(size):
                        self.pendingTargetDeletes.append((directory, name, size))
                    else:
                        self.retainedTargets.add(alias_key(posixpath.join(directory, name)))
        visit('')
        self.pendingTargetDeletes.extend(directoryRemovals)

    @contextmanager
    def mutationGuard(self):
        expectedIdentity = getattr(self, 'sourceSnapshotIdentity', None)
        if expectedIdentity is None:
            raise RuntimeError(G('sync_identity_missing'))
        with configService.GLOBAL_EXCLUDE_LOCK:
            globalExclude = configService.getGlobalExclude()
            currentJob = jobMapper.getJobById(self.job['id'])
            currentIdentity = jobMapper.sourceSnapshotIdentity(currentJob, globalExclude)
            if currentIdentity != expectedIdentity:
                raise RuntimeError(G('sync_identity_changed'))
            if self.breakFlag or self.scanFailed:
                raise RuntimeError(G('sync_remove_canceled'))
            if getattr(self.openlistClient, 'isBuiltin', False) is True:
                engineService.requireNotQuarantined(self.openlistClient.openlistId)
            yield

    def deleteWithIdentityGuard(self, path, names, scanInterval, *, emptyDirectory=False, scannedFile=None):
        # OpenList does not provide a remote compare-and-delete operation.
        with self.mutationGuard():
            if emptyDirectory:
                # The driver must refuse non-empty directories at execution time.
                # Neither OpenList /remove nor /remove_empty_directory has this contract.
                remove = getattr(self.openlistClient, 'rmdirIfEmpty', None)
                return callable(remove) and remove(path + names[0]) is True
            if scannedFile is not None:
                size, baseline = scannedFile
                try:
                    before = self.openlistClient.fileInfo(posixpath.join(path, names[0]))
                except FileNotFoundError:
                    return True
                if (not isinstance(before, dict) or before.get('is_dir') is not False
                        or type(before.get('size')) is not int or before['size'] != size
                        or not self.fileSizeAllowed(before['size'])
                        or baseline is not None and self._moveVersion(before) != baseline):
                    raise ValueError(G('sync_target_changed'))
            self.openlistClient.deleteFile(path, names, scanInterval)
            return True

    def commitSourceSnapshot(self):
        if (getattr(self, 'isRetry', False) or self.breakFlag or self.scanFailed or self.sourceScanFailed
                or not self.sourceScanAttempted or any(item.get('status') != 2 for item in self.finish)):
            return
        entries = self.sourceSnapshot.values()
        if self.job.get('method') == 2 and self.movedSourcePaths:
            entries = (entry for entry in entries
                       if entry['isDir'] or not self.fileSizeAllowed(entry['size'])
                       or entry['path'] not in self.movedSourcePaths)
        try:
            jobMapper.replaceSourceSnapshot(
                self.job['id'], entries, self.sourceSnapshotIdentity, self.fullCompare)
        except Exception as exc:
            logger = logging.getLogger()
            logger.exception(exc)
            self.copyHook(self._normalizedVirtualRoot(self.job['srcPath']), None, None, None,
                          status=7, errMsg=str(exc), isPath=1)

    _moveHashes = staticmethod(contentHashes)

    @classmethod
    def _moveVersion(cls, metadata):
        if not isinstance(metadata, dict):
            return None
        hashes = cls._moveHashes(metadata)
        for algorithm in ('sha512', 'sha256', 'sha1', 'md5'):
            if algorithm in hashes:
                return ('digest', algorithm, hashes[algorithm])
        for field in ('fingerprint', 'modified', 'updated_at'):
            value = metadata.get(field)
            if value not in (None, ''):
                return ('version', field, str(value))
        return None

    def _sourceMoveBaseline(self, srcPath, fileName, listedSize):
        info = self.moveScanMetadata.get(self._moveGroupKey(srcPath, fileName))
        size = info.get('size') if isinstance(info, dict) else None
        version = self._moveVersion(info)
        if (not isinstance(info, dict) or info.get('is_dir') is not False or type(size) is not int
                or size < 0 or size != listedSize or version is None):
            return None
        return {'size': size, 'version': version, 'metadata': info}

    def _moveGroupKey(self, srcPath, fileName):
        return (srcPath.rstrip('/') + '/', fileName)

    def _registerMoveTarget(self, srcPath, dstPath, fileName, listedSize):
        key = self._moveGroupKey(srcPath, fileName)
        with self.moveLock:
            group = self.moveGroups.get(key)
            scanned = self.moveScanMetadata.get(key)
            if group is None:
                baseline = None
                error = None
                try:
                    baseline = self._sourceMoveBaseline(srcPath, fileName, listedSize)
                    if baseline is None:
                        error = 'source has no reliable version baseline from /api/fs/list'
                except Exception as exc:
                    error = f'source baseline metadata unavailable: {exc}'
                group = {
                    'srcPath': srcPath.rstrip('/') + '/', 'fileName': fileName,
                    'size': listedSize, 'baseline': baseline, 'error': error,
                    'targets': {}, 'items': [], 'finalized': False, 'itemsRecorded': False,
                }
                self.moveGroups[key] = group
            elif (scanned is None or scanned.get('size') != group['size'] or not group['baseline']
                  or self._moveVersion(scanned) != group['baseline']['version']):
                group['error'] = group['error'] or 'source changed or version metadata differed during scanning'
            target = dstPath.rstrip('/') + '/'
            if target in group['targets']:
                return key, False
            group['targets'][target] = {'status': None, 'errMsg': None}
            return key, True

    def recordMoveCopy(self, key, dstPath, status, errMsg, srcPath, fileName, size, taskId, createTime,
                       rapidUpload=0):
        with self.moveLock:
            group = self.moveGroups[key]
            group['targets'][dstPath.rstrip('/') + '/'] = {'status': status, 'errMsg': errMsg}
            group['items'].append({
                'srcPath': srcPath, 'dstPath': dstPath, 'fileName': fileName, 'fileSize': size,
                'openlistTaskId': taskId, 'status': status, 'errMsg': errMsg,
                'rapidUpload': 1 if (rapidUpload is True or rapidUpload == 1) and status == 2 else 0,
                'createTime': createTime,
            })

    def _verifyMoveTarget(self, path, baseline, sourcePath=None):
        try:
            target = self.openlistClient.fileInfo(path)
        except Exception as exc:
            if '404' in str(exc):
                return 'target missing (fs/get returned not found)'
            return f'target verification request failed: {exc}'
        if not isinstance(target, dict) or target.get('is_dir') is not False or type(target.get('size')) is not int:
            return 'target missing or is not a file'
        if target.get('size') != baseline['size']:
            return f"target size mismatch: expected {baseline['size']}, got {target.get('size')}"
        try:
            source_hashes = self._moveHashes(baseline['metadata'])
            target_hashes = self._moveHashes(target)
        except ValueError:
            return 'target has conflicting content hashes'
        common_algorithms = set(source_hashes) & set(target_hashes)
        if not common_algorithms:
            if sourcePath and getattr(self.openlistClient, 'isBuiltin', False) is True:
                try:
                    digest = self.openlistClient.contentDigest
                    left = contentHashes({'sha256': digest(sourcePath, lambda: self.breakFlag)})
                    if left and left == contentHashes({'sha256': digest(path, lambda: self.breakFlag)}):
                        return None
                    return 'target hash mismatch'
                except Exception as exc:
                    return f'content verification failed: {exc}'
            return 'target has no comparable content hash; copy cannot be verified'
        if any(source_hashes[algorithm] != target_hashes[algorithm]
               for algorithm in common_algorithms):
            return 'target hash mismatch'
        return None

    @staticmethod
    def _normalizedDirectory(path):
        path = str(path or '').strip()
        if not path.endswith('/'):
            path += '/'
        return path

    def _expectedMoveTargets(self, group):
        source_root = self._normalizedDirectory(self.job.get('srcPath'))
        source_dir = self._normalizedDirectory(group['srcPath'])
        if not source_dir.startswith(source_root):
            return set()
        relative_dir = source_dir[len(source_root):]
        expected = set()
        for root in (self.job.get('dstPath') or '').split(':'):
            if root.strip():
                expected.add(self._normalizedDirectory(self._normalizedDirectory(root.strip()) + relative_dir))
        return expected

    @staticmethod
    def _directoriesOverlap(first, second):
        first = JobTask._normalizedDirectory(first)
        second = JobTask._normalizedDirectory(second)
        return first == second or first.startswith(second) or second.startswith(first)

    def _movePathConflict(self, group):
        source_root = self._normalizedDirectory(self.job.get('srcPath'))
        source_dir = self._normalizedDirectory(group['srcPath'])
        targets = sorted(self._expectedMoveTargets(group))
        if any(self._directoriesOverlap(source_dir, target) for target in targets):
            return 'source and destination paths overlap; source retained'
        if any(self._directoriesOverlap(left, right)
               for index, left in enumerate(targets) for right in targets[index + 1:]):
            return 'destination paths overlap; source retained'
        if not source_dir.startswith(source_root):
            return 'source path is outside the configured source root; source retained'
        return None

    def finalizeMoves(self):
        if self.job.get('method') != 2:
            return
        if self.breakFlag:
            self._abortMoveGroups()
            return
        if self.scanFailed:
            with self.moveLock:
                incomplete = list(self.moveGroups.values())
            for group in incomplete:
                self._failMoveGroup(group, 'source or target directory scan failed; source retained')
            return
        with self.moveLock:
            groups = list(self.moveGroups.items())
        moved = set()
        for key, group in groups:
            if self.breakFlag:
                self._failMoveGroup(group, 'job was aborted before move verification completed')
                continue
            with self.moveLock:
                if group['finalized']:
                    continue
                group['finalized'] = True
            expected_targets = self._expectedMoveTargets(group)
            registered_targets = set(group['targets'])
            reason = group['error'] or self._movePathConflict(group)
            if not reason and registered_targets != expected_targets:
                reason = 'target set incomplete: not every configured destination was scanned and registered'
            if not reason and any(state['status'] != 2 for state in group['targets'].values()):
                reason = 'one or more target copy tasks failed or did not finish successfully'
            if not reason and not group['baseline']:
                reason = 'source has no reliable version baseline'
            if not reason:
                for target_dir in sorted(group['targets']):
                    if self.breakFlag:
                        reason = 'job was aborted before move verification completed'
                        break
                    reason = self._verifyMoveTarget(target_dir + group['fileName'], group['baseline'],
                                                    group['srcPath'] + group['fileName'])
                    if reason:
                        break
            if not reason:
                if self.breakFlag:
                    reason = 'job was aborted before source verification'
                try:
                    if reason:
                        source = None
                    else:
                        source = self.openlistClient.fileInfo(group['srcPath'] + group['fileName'])
                except Exception as exc:
                    if '404' in str(exc):
                        reason = 'source has changed or was removed (fs/get returned not found)'
                    else:
                        reason = f'source verification request failed: {exc}'
                else:
                    if not reason:
                        if not isinstance(source, dict) or source.get('is_dir') is not False or type(source.get('size')) is not int:
                            reason = 'source verification failed: source missing or is not a file'
                        elif source.get('size') != group['baseline']['size']:
                            reason = 'source has changed: size differs from the scanned baseline'
                        elif self._moveVersion(source) is None:
                            reason = 'source version marker missing during fresh verification'
                        elif self._moveVersion(source) != group['baseline']['version']:
                            reason = 'source has changed: version marker differs from the scanned baseline'
            if not reason and self.breakFlag:
                reason = 'job was aborted before source deletion'
            if not reason:
                try:
                    if getattr(self.openlistClient, 'isBuiltin', False) is True:
                        src = group['srcPath'] + group['fileName']
                        if any(self.openlistClient.movePathsOverlap(src, dst + group['fileName']) is not False
                               for dst in sorted(expected_targets)):
                            raise ValueError('source and destination may be the same physical object')
                    self.deleteWithIdentityGuard(group['srcPath'], [group['fileName']], 0)
                except Exception as exc:
                    reason = f'source delete failed after verification: {exc}'
            if reason:
                self._failMoveGroup(group, reason)
            else:
                relativePath = (group['srcPath'] + group['fileName'])[
                    len(self._normalizedVirtualRoot(self.job['srcPath'])):]
                moved.add(relativePath)
                if not group['items']:
                    group['items'].append({
                        'srcPath': group['srcPath'], 'dstPath': None, 'fileName': group['fileName'],
                        'fileSize': group['size'], 'openlistTaskId': None, 'status': 2, 'errMsg': None,
                        'createTime': int(time.time()), 'isPath': 0,
                    })
            self._appendMoveGroupItems(group)
        self.movedSourcePaths.update(moved)
        if moved and self.sourceScanAttempted and self.scanFinish and not self.sourceScanFailed and not self.isRetry:
            self.removeEmptiedSourceDirs(moved)

    def removeEmptiedSourceDirs(self, moved):
        def parents(relative):
            parts = relative.split('/')
            if any(part in ('', '.', '..') or '\\' in part or '\x00' in part for part in parts):
                return ()
            return ('/'.join(parts[:end]) for end in range(1, len(parts)))

        root = self._normalizedVirtualRoot(self.job['srcPath'])
        candidates = {p for f in moved for p in parents(f) if self.sourceSnapshot.get(p, {}).get('isDir')}
        if not candidates:
            return
        if not callable(getattr(self.openlistClient, 'rmdirIfEmpty', None)):
            logging.getLogger().info(G('move_dir_cleanup_unsupported').format(self.job['id']))
            return
        # Keep ancestors of anything that was scanned but not moved, even if a later listing omits it.
        for path in self.sourceSnapshot.keys() - self.movedSourcePaths - candidates:
            candidates.difference_update(parents(path))
        for item in self.finish:
            if item['status'] == 2:
                continue
            src = item.get('srcPath')
            if not src or not src.startswith(root) or item.get('isPath'):
                return  # A directory-level error has no reliable per-file delivery set.
            candidates.difference_update(parents(src[len(root):] + item['fileName']))

        retainedParents = set()
        for path in sorted(candidates, key=lambda p: (-p.count('/'), p)):
            if self.breakFlag or self.scanFailed:
                return
            if path in retainedParents:
                continue
            parent, name = self.entryLocation(root, path)
            try:
                if not self.deleteWithIdentityGuard(parent, [name], 0, emptyDirectory=True):
                    retainedParents.update(parents(path))
                    continue
            except Exception as exc:
                self.copyHook(root + path + '/', None, None, None, status=7, isPath=1,
                              copyType=2, errMsg=G('move_dir_cleanup_failed').format(exc))
                return  # Never remove an ancestor after an ambiguous remote outcome.
            del self.sourceSnapshot[path]
            self.copyHook(root + path + '/', None, None, None, status=2, isPath=1, copyType=2)

    def _failMoveGroup(self, group, reason):
        existing_targets = {item['dstPath'].rstrip('/') + '/' for item in group['items'] if item.get('dstPath')}
        for item in group['items']:
            item['status'] = 7
            item['errMsg'] = f'Source retained: {reason}'
        expected_targets = self._expectedMoveTargets(group)
        group['targets'].update({target: {'status': None, 'errMsg': reason}
                                 for target in expected_targets if target not in group['targets']})
        for target in group['targets']:
            if target not in existing_targets:
                group['items'].append({
                    'srcPath': group['srcPath'], 'dstPath': target, 'fileName': group['fileName'],
                    'fileSize': group['size'], 'openlistTaskId': None, 'status': 7,
                    'errMsg': f'Source retained: {reason}', 'createTime': int(time.time()), 'isPath': 0,
                })
        self._appendMoveGroupItems(group)

    def _appendMoveGroupItems(self, group):
        with self.moveLock:
            if group['itemsRecorded']:
                return
            group['itemsRecorded'] = True
            origins = getattr(self, 'retryMoveOrigins', {}).get(self._moveGroupKey(group['srcPath'], group['fileName']), {})
            if origins:
                failure = next((row for row in group['items'] if row['status'] != 2), None)
                outcome = (7, failure['errMsg']) if failure is not None else (2, None)
                self.retryMoveResults.update(dict.fromkeys(origins, outcome))
            for item in group['items']:
                self.finish.append({
                    'taskId': self.taskId,
                    'srcPath': item['srcPath'],
                    'dstPath': item['dstPath'],
                    'isPath': item.get('isPath', 0),
                    'fileName': item['fileName'],
                    'fileSize': item['fileSize'],
                    'type': 2,
                    'openlistTaskId': item['openlistTaskId'],
                    'originalItemId': next((oid for oid, dst in origins.items() if dst == item['dstPath']), next(iter(origins), None)),
                    'rapidUpload': item.get('rapidUpload', 0) if item['status'] == 2 else 0,
                    'status': item['status'],
                    'errMsg': item['errMsg'],
                    'createTime': item['createTime'],
                })

    def _abortMoveGroups(self):
        with self.moveLock:
            groups = list(self.moveGroups.values())
        for group in groups:
            self._failMoveGroup(group, 'job aborted before move verification; source retained')

    def requestBreak(self):
        self.breakFlag = True
        if getattr(self, 'queueSpace', None) is not None:
            with self.queueSpace:
                self.queueSpace.notify()
        if getattr(self, 'isRetry', False):
            with self.retryQueueLock:
                self.retryQueueClosed = True
                self.retryQueueLock.notify_all()

    def checkTimeout(self):
        try:
            timeoutHours = float(getConfig()['server'].get('timeout', 72))
            timeoutSeconds = timeoutHours * 3600 if math.isfinite(timeoutHours) and timeoutHours > 0 else 0
        except (TypeError, ValueError, OverflowError, KeyError):
            timeoutSeconds = 72 * 3600
        self.timeoutSeconds = timeoutSeconds
        if not self.breakFlag and timeoutSeconds > 0 and time.monotonic() - self.startedAt >= timeoutSeconds:
            self.timedOut = True
            self.requestBreak()
    def copyFile(self, srcPath, dstPath, fileName, fileSize):
        """
        复制文件
        vm.job['method']: 0-仅新增，1-全同步，2-移动模式
        vm.job['copyHook']: 复制文件回调，（srcPath, dstPath, name, size, openlistTaskId=None, status=0, errMsg=None, isPath=0）
        vm.job['delHook']: 删除文件回调，（dstPath, name, size, status=2:2-成功、7-失败, errMsg=None, isPath=0）
        :param srcPath: 源目录
        :param dstPath: 目标目录
        :param fileName: 文件名
        :param fileSize: 文件大小
        :return:
        """
        if self.breakFlag:
            return
        if getattr(self, 'pendingMirrorWrites', None) is not None:
            self.pendingMirrorWrites.append((srcPath, dstPath, fileName, fileSize))
            return
        # Only the scanner produces transfer items. Preflight still finishes before admitting any writes.
        if len(self.waiting) >= _MAX_WAITING_COPY:
            with self.queueSpace:
                self.queueSpace.wait_for(lambda: self.breakFlag or len(self.waiting) < _MAX_WAITING_COPY)
            if self.breakFlag:
                return
        copyItem = CopyItem(srcPath, dstPath, fileName, fileSize, self.job['method'], self)
        copyItem.canVerifyDelivery = (dstPath, fileName) in getattr(self, 'deliveryBaselines', ())
        if copyItem.copyType == 2:
            copyItem.moveKey, is_new_target = self._registerMoveTarget(srcPath, dstPath, fileName, fileSize)
            if not is_new_target:
                return
        copyItem.originalItemId = getattr(self, 'preparingRetryId', None)
        if copyItem.originalItemId is not None:
            with self.retryQueueLock:
                self.retryOutstanding += 1
        self.waiting.append(copyItem)

    def hasFileSizeFilter(self):
        return self.job.get('minFileSize') is not None or self.job.get('maxFileSize') is not None

    def fileSizeAllowed(self, fileSize):
        return isFileSizeAllowed(fileSize, self.job.get('minFileSize'), self.job.get('maxFileSize'))

    def delFile(self, path, fileName, size):
        """
        删除文件（或目录）
        self.job['method']: 0-仅新增，1-全同步，2-移动模式
        self.copyHook: 复制文件回调，（srcPath, dstPath, name, size, openlistTaskId=None, status=0, errMsg=None, isPath=0, createTime）
        self.delHook: 删除文件回调，（dstPath, name, size, status=2:2-成功、7-失败, errMsg=None, isPath=0, createTime）
        :param path: 所在路径
        :param fileName: 文件名（或目录名）
        :param size: 大小（文件）或空对象（目录）
        :return:
        """
        if self.breakFlag:
            return
        isPath = fileName.endswith('/')
        status = 2
        errMsg = None
        createTime = int(time.time())
        fingerprint = None
        try:
            if isPath:
                if not self.deleteWithIdentityGuard(path, [fileName[:-1]], self.job['scanIntervalT'], emptyDirectory=True):
                    return False
            else:
                detail = getattr(self, 'targetScanMetadata', {}).get((self._normalizedVirtualRoot(path), fileName))
                fingerprint = self.deleteFileFingerprint(detail)
                self.deleteWithIdentityGuard(path, [fileName], self.job['scanIntervalT'],
                                             scannedFile=(size, self._moveVersion(detail)))
        except Exception as e:
            status = 7
            errMsg = str(e)
        self.delHook(path, fileName, None if isPath else size, status, errMsg, isPath, createTime,
                     fingerprint, getattr(self, 'preparingRetryId', None))
        return status == 2

    def listDir(self, path, firstDst, spec, rootPath, isSrc=True, ignoreError=False, forceRefresh=False, *, fresh=False):
        """
        列出目录
        self.job['useCacheT']: 扫描目标目录时，是否使用缓存，0-不使用，1-使用
        self.job['scanIntervalT']: 目标目录扫描间隔，单位秒
        self.job['useCacheS']: 扫描源目录时，是否使用缓存，0-不使用，1-使用
        self.job['scanIntervalS']: 源目录扫描间隔，单位秒
        :param path:
        :param firstDst: 是否是第一个目标目录（如果是，将完整扫描源目录，否则使用缓存扫描源目录）
        :param spec:
        :param rootPath:
        :param isSrc:
        :param ignoreError: 是否忽略错误（不记录日志和回调）
        :return:
        """
        useCache = 1 if isSrc and not firstDst else self.job[f"useCache{'S' if isSrc else 'T'}"]
        builtin = getattr(self.openlistClient, 'isBuiltin', False) is True
        # A cached listing cannot authorize either side of a removal.
        safetyScan = (fresh or forceRefresh or self.job.get('method') in (1, 2) or getattr(self, 'isRetry', False)
                      or self.job.get('sourceMode') == 1 and (isSrc or getattr(self, 'fullCompare', False)))
        if fresh or forceRefresh or (isSrc and self.job.get('sourceMode', 0) == 1) or builtin and safetyScan:
            useCache = 0
        scanInterval = self.job[f"scanInterval{'S' if isSrc else 'T'}"]
        sourceToken = source_listing.set(isSrc)
        try:
            if callable(getattr(self.openlistClient, 'fileListDetailApi', None)):
                details = self.openlistClient.fileListDetailApi(path, useCache, scanInterval, spec, rootPath)
                entries = {name: {} if detail.get('is_dir') else detail.get('size')
                           for name, detail in details.items()}
                if isSrc:
                    self.sourceScanAttempted = True
                    self.recordSourceEntries(path, rootPath, entries, details)
                elif builtin or self.job.get('method') != 0 or getattr(self, 'isRetry', False):
                    # Ordinary external copies compare sizes; only mirror/move safety or built-in hashes need details.
                    for name, detail in details.items():
                        self.targetScanMetadata.setdefault((self._normalizedVirtualRoot(path), name), detail)
                if isSrc and self.job.get('method') == 2:
                    for name, detail in details.items():
                        if not name.endswith('/'):
                            self.moveScanMetadata[self._moveGroupKey(path, name)] = detail
                return entries
            entries = self.openlistClient.fileListApi(path, useCache, scanInterval, spec, rootPath)
            if isSrc:
                self.sourceScanAttempted = True
                self.recordSourceEntries(path, rootPath, entries)
            return entries
        except Exception as e:
            if isSrc:
                self.sourceScanAttempted = True
                self.sourceScanFailed = True
                self.scanFailed = True
            if ignoreError:
                raise e
            logger = logging.getLogger()
            errMsg = G('scan_error').format(G('src' if isSrc else 'dst'), str(e))
            logger.error(errMsg)
            logger.exception(e)
            self.copyHook(path if isSrc else None, None if isSrc else path, None, None, status=7, errMsg=errMsg,
                          isPath=1)
            raise e
        finally:
            source_listing.reset(sourceToken)

    @staticmethod
    def _snapshotFingerprint(detail):
        if not isinstance(detail, dict):
            return None
        raw = detail.get('fingerprint')
        if isinstance(raw, str) and raw:
            return raw
        version = JobTask._moveVersion(detail)
        return json.dumps(version, ensure_ascii=False, separators=(',', ':')) if version else None

    def recordSourceEntries(self, path, rootPath, entries, details=None):
        root = self._normalizedVirtualRoot(rootPath)
        current = self._normalizedVirtualRoot(path)
        relativeBase = current[len(root):].strip('/') if current.startswith(root) else ''
        for name, size in entries.items():
            isDir = name.endswith('/')
            cleanName = name[:-1] if isDir else name
            if not cleanName or cleanName in ('.', '..') or '/' in cleanName or '\\' in cleanName:
                raise ValueError('source listing returned an unsafe virtual path')
            relativePath = posixpath.join(relativeBase, cleanName)
            detail = (details or {}).get(name)
            entry = {
                'path': relativePath,
                'isDir': 1 if isDir else 0,
                'size': None if isDir else size,
            }
            hashes = contentHashes(detail)
            if hashes:
                entry['contentHashes'] = hashes
            fingerprint = self._snapshotFingerprint(detail)
            if fingerprint is not None:
                entry['fingerprint'] = fingerprint
            self.sourceSnapshot[relativePath] = entry

    def checkpointSourceFile(self, srcPath, dstPath, fileName):
        """Advance one source file after every configured target accepted it."""
        if (getattr(self, 'isRetry', False) or self.job.get('sourceMode') != 1
                or self.breakFlag or self.scanFailed or self.sourceScanFailed
                or self.sourceSnapshotIdentity is None):
            return
        srcRoot = self._normalizedVirtualRoot(self.job['srcPath'])
        current = self._normalizedVirtualRoot(srcPath)
        if not current.startswith(srcRoot):
            return
        relative = (current[len(srcRoot):].strip('/') + '/' + fileName).strip('/')
        entry = self.sourceSnapshot.get(relative)
        if entry is None or entry['isDir'] or not self.fileSizeAllowed(entry['size']):
            return
        roots = [root.strip() for root in (self.job.get('dstPath') or '').split(':') if root.strip()]
        expected = {self.entryLocation(self._normalizedVirtualRoot(root), relative)[0]
                    for root in roots}
        targetDir = self._normalizedVirtualRoot(dstPath)
        if targetDir not in expected:
            return
        with self.deliveredLock:
            delivered = self.deliveredSourceFiles.setdefault(relative, set())
            delivered.add(targetDir)
            if not expected.issubset(delivered):
                return
            directories = []
            parent = posixpath.dirname(relative)
            while parent:
                directory = self.sourceSnapshot.get(parent)
                if directory and directory['isDir']:
                    directories.append(directory)
                parent = posixpath.dirname(parent)
            try:
                jobMapper.checkpointSourceFile(
                    self.job['id'], entry, self.sourceSnapshotIdentity, directories)
            except Exception as exc:
                logging.getLogger().exception(exc)
                self.copyHook(srcPath, dstPath, fileName, entry['size'], status=7, errMsg=str(exc))
            else:
                del self.deliveredSourceFiles[relative]

    def deleteTargetOnlyDir(self, dstPath, spec, dstRootPath, firstDst):
        """Plan eligible file removals first and nonrecursive rmdir last."""
        if self.breakFlag:
            return
        try:
            dstFiles = self.listDir(dstPath, firstDst, spec, dstRootPath, False)
        except Exception:
            self.scanFailed = True
            return
        for key, size in dstFiles.items():
            if self.breakFlag:
                return
            if key.endswith('/'):
                self.deleteTargetOnlyDir(dstPath + key, spec, dstRootPath, firstDst)
            elif self.fileSizeAllowed(size):
                self.pendingTargetDeletes.append((dstPath, key, size))
        if getattr(self, 'pendingMirrorWrites', None) is not None:
            parent, name = posixpath.split(dstPath.rstrip('/'))
            self.pendingTargetDeletes.append((self._normalizedVirtualRoot(parent), name + '/', None))

    def filterMirrorTarget(self, directory, root, entries, spec):
        if not spec:
            return entries
        relative = posixpath.relpath(directory, root)
        prefix = '' if relative == '.' else relative + '/'
        allowed = {}
        for name, value in entries.items():
            if spec.match_file(prefix + name):
                self.retainedTargets.add(alias_key(posixpath.join(directory, name).rstrip('/')))
            else:
                allowed[name] = value
        return allowed

    def targetView(self, root, spec):
        if getattr(self.openlistClient, 'isBuiltin', False) is True:
            # A new scan view also bypasses the previous Aliyun directory scan state.
            view = self.openlistClient.forSync()
            return TargetView(root, lambda path: view.fileListApi(path, 0, self.job['scanIntervalT']), spec, self.fileSizeAllowed)
        def read(directory):
            return self.listDir(directory, True, None, root, isSrc=False, ignoreError=True, forceRefresh=True)
        return TargetView(root, read, spec, self.fileSizeAllowed)

    def checkRetryDestination(self, root, relative, spec):
        if self.targetView(root, spec).inspect(posixpath.join(root, relative), False):
            raise ValueError(G('sync_target_conflict'))

    def applyMirrorPlan(self):
        writes, self.pendingMirrorWrites = self.pendingMirrorWrites, None
        views = {self._normalizedVirtualRoot(root): self.targetView(root, self.mirrorSpec)
                 for root in self.job['dstPath'].split(':') if root.strip()}
        def retained(path):
            while path and path != '/':
                if alias_key(path) in self.retainedTargets:
                    return True
                path = posixpath.dirname(path)
            return False

        def inspect(path, is_dir):
            if retained(path):
                raise ValueError(G('sync_target_conflict'))
            root = next(root for root in views if (path.rstrip('/') + '/').startswith(root))
            return views[root].inspect(path, is_dir)

        # Do not submit the first write until every touched parent on every target is readable.
        # Previously matched move entries can authorize deleting the source, even without a write.
        for group in self.moveGroups.values():
            for dst in group['targets']:
                if inspect(dst + group['fileName'], False):
                    raise ValueError(G('sync_target_conflict'))
        removals = {posixpath.join(path, name).rstrip('/'): (path, name, size)
                    for path, name, size in self.pendingTargetDeletes if not retained(posixpath.join(path, name).rstrip('/'))}
        deleted_keys = {alias_key(path) for path in removals}
        conflicts = {}
        ordinary = []
        for write in writes:
            if self.breakFlag:
                return
            src, dst, name, size = write
            target = posixpath.join(dst, name or '').rstrip('/') or '/'
            conflict = inspect(target, name is None)
            if conflict:
                wanted, old = conflict
                if self.job['method'] != 1 or old not in removals or getattr(self.openlistClient, 'isBuiltin', False) is not True:
                    raise ValueError(G('sync_target_conflict'))
                conflicts.setdefault((wanted, old), []).append(write)
            else:
                ancestor = target
                while ancestor and ancestor != '/':
                    if alias_key(ancestor) in deleted_keys:
                        raise ValueError(G('sync_target_changed'))
                    ancestor = posixpath.dirname(ancestor)
                ordinary.append(write)

        obsolete_by_root = {old: {} for _, old in conflicts}
        for path in list(removals) if conflicts else ():
            old = path
            while old != '/' and old not in obsolete_by_root:
                old = posixpath.dirname(old)
            if old in obsolete_by_root:
                parent, name, _ = removals.pop(path)
                obsolete_by_root[old][path[len(old):].lstrip('/')] = self.targetScanMetadata[(parent, name)]
        for (wanted, old), items in conflicts.items():
            directories, files = set(), []
            for src, dst, name, size in items:
                path = posixpath.join(dst, name or '').rstrip('/')
                relative = path[len(wanted):].lstrip('/')
                if name is None:
                    directories.add(relative)
                else:
                    files.append((relative, posixpath.join(src, name), size))
            if self.breakFlag:
                return
            from service.storage.mirrorReplace import replace_local_conflict
            limit = self.openlistClient.copyLimiterForPath(wanted)
            while not limit.tryAcquire():
                if self.breakFlag:
                    return
                time.sleep(.2)
            try:
                replace_local_conflict(self.openlistClient, old, wanted, directories, files, obsolete_by_root[old],
                                       lambda: self.breakFlag or self.scanFailed, self.mutationGuard)
            finally:
                limit.release()
            for src, dst, name, size in items:
                self.copyHook(src, dst, name, size, status=2, isPath=int(name is None))
                if name is not None:
                    self.checkpointSourceFile(src, dst, name)
        for src, dst, name, size in ordinary:
            if self.breakFlag or self.scanFailed:
                return
            if name is None:
                self.ensurePath(dst)
                self.copyHook(src, dst, None, None, status=2, isPath=1)
            else:
                self.copyFile(src, dst, name, size)
        self.remainingMirrorDeletes = list(removals.values())

    def finishMirrorDeletes(self):
        if self.breakFlag or self.scanFailed or any(row['status'] != 2 for row in self.finish):
            return
        for path, name, size in getattr(self, 'remainingMirrorDeletes', ()):
            if self.breakFlag or self.scanFailed:
                return
            self.delFile(path, name, size)

    def ensurePath(self, path):
        if self.breakFlag:
            return
        scanInterval = self.job['scanIntervalT']
        segs = [s for s in path.split('/') if s]
        cur = '/'
        for s in segs:
            cur = cur + s + '/'
            try:
                self.openlistClient.fileListApi(cur, 0, scanInterval, None, cur)
            except FileNotFoundError:
                self.openlistClient.mkdir(cur, scanInterval)

    def syncWithHave(self, srcPath, dstPath, spec, srcRootPath, dstRootPath, firstDst):
        """
        扫描并同步-目标目录存在目录（意味着要继续扫描目标目录）
        :param srcPath: 来源路径，以/结尾
        :param dstPath: 目标路径，以/结尾
        :param spec: 排除项规则
        :param srcRootPath: 来源目录根目录，以/结尾
        :param dstRootPath: 目标目录根目录，以/结尾
        :param firstDst: 是否是第一个目标目录（如果是，将完整扫描源目录，否则使用缓存扫描源目录）
        :return:
        """
        if self.breakFlag:
            return
        try:
            srcFiles = self.listDir(srcPath, firstDst, spec, srcRootPath)
            try:
                mirror = self.job['method'] == 1
                dstFiles = self.listDir(dstPath, firstDst, None if mirror else spec, dstRootPath, False, ignoreError=True)
                if mirror:
                    dstFiles = self.filterMirrorTarget(dstPath, dstRootPath, dstFiles, spec)
            except Exception as exc:
                if not isinstance(exc, FileNotFoundError):
                    self.scanFailed = True
                    reason = f'target directory scan failed: {exc}'
                    self.copyHook(None, dstPath, None, None, status=7, errMsg=reason, isPath=1)
                    if self.job.get('method') == 2:
                        for key, size in srcFiles.items():
                            if key.endswith('/') or not self.fileSizeAllowed(size):
                                continue
                            move_key, is_new_target = self._registerMoveTarget(srcPath, dstPath, key, size)
                            if is_new_target:
                                self.recordMoveCopy(move_key, dstPath, 7, reason, srcPath, key, size,
                                                    None, int(time.time()))
                    return
                self.syncWithOutHave(srcPath, dstPath, spec, srcRootPath, dstRootPath, firstDst)
                return
        except Exception:
            self.scanFailed = True
            return
        if (srcPath.rstrip('/') == srcRootPath.rstrip('/') and not srcFiles
                and self.job['method'] == 1
                and (dstFiles or self.previousSourceSnapshot)):
            self.scanFailed = True
            self.copyHook(srcPath, None, None, None, status=7,
                          errMsg='Full sync cleanup skipped: source root is empty; target was preserved.',
                          isPath=1)
            return
        targetNames = {name.rstrip('/').casefold() for name in dstFiles}
        for key in srcFiles.keys():
            # 如果是文件
            if not key.endswith('/'):
                if not self.fileSizeAllowed(srcFiles[key]):
                    continue
                # 目标目录没有这个文件或文件大小不匹配(即需要同步)
                relative = posixpath.relpath(srcPath + key, srcRootPath)
                source = self.sourceSnapshot.get(relative, {})
                target = self.targetScanMetadata.get((self._normalizedVirtualRoot(dstPath), key), {})
                previous = (getattr(self, 'previousSourceSnapshot', None) or {}).get(relative)
                changed = previous is not None and self._sourceEntryChanged(previous, source)
                differentSize = key in dstFiles and dstFiles[key] != srcFiles[key]
                comparable = getattr(self.openlistClient, 'isBuiltin', False) is True
                if key not in dstFiles or differentSize or changed or (comparable and contentHashesDiffer(source, target)):
                    if isinstance(self.openlistClient, engineService.OpenListClient) and (differentSize or key.casefold() not in targetNames):
                        self.deliveryBaselines.add((dstPath, key))
                    self.copyFile(srcPath, dstPath, key, srcFiles[key])
                elif self.job['method'] == 2:
                    move_key, is_new_target = self._registerMoveTarget(srcPath, dstPath, key, srcFiles[key])
                    if is_new_target:
                        self.recordMoveCopy(move_key, dstPath, 2, None, srcPath, key, srcFiles[key], None,
                                            int(time.time()))
            # 如果是目录
            else:
                # 目标目录没有这个目录
                if key not in dstFiles:
                    self.syncWithOutHave(srcPath + key, dstPath + key, spec, srcRootPath, dstRootPath,
                                         firstDst)
                # 目标目录有这个目录，继续递归
                else:
                    self.syncWithHave(srcPath + key, dstPath + key, spec, srcRootPath, dstRootPath,
                                      firstDst)
        if self.job['method'] == 1 and not self.scanFailed:
            protected = {name.casefold() for name, size in srcFiles.items()
                         if not name.endswith('/') and not self.fileSizeAllowed(size)}
            for dstKey, size in dstFiles.items():
                if dstKey in srcFiles or dstKey.rstrip('/').casefold() in protected:
                    continue
                if dstKey.endswith('/'):
                    self.deleteTargetOnlyDir(dstPath + dstKey, spec, dstRootPath, firstDst)
                elif self.fileSizeAllowed(size):
                    self.pendingTargetDeletes.append((dstPath, dstKey, size))
                elif getattr(self, 'pendingMirrorWrites', None) is not None:
                    self.retainedTargets.add(alias_key(posixpath.join(dstPath, dstKey)))

    def syncWithOutHave(self, srcPath, dstPath, spec, srcRootPath, dstRootPath, firstDst):
        """
        扫描并同步-目标目录为空
        :param srcPath: 来源路径，以/结尾
        :param dstPath: 目标路径，以/结尾
        :param spec:
        :param srcRootPath:
        :param dstRootPath:
        :param firstDst:
        :return:
        """
        if self.breakFlag:
            return
        if getattr(self, 'pendingMirrorWrites', None) is not None:
            self.pendingMirrorWrites.append((srcPath, dstPath, None, None))
        else:
            try:
                self.ensurePath(dstPath)
            except Exception as exc:
                self.copyHook(srcPath, dstPath, None, None, status=7, errMsg=str(exc), isPath=1)
                return
            self.copyHook(srcPath, dstPath, None, None, status=2, isPath=1)
        try:
            srcFiles = self.listDir(srcPath, firstDst, spec, srcRootPath)
        except Exception:
            self.scanFailed = True
            # 已在listDir做出日志打印等操作，此处啥都不用做
            return
        for key in srcFiles.keys():
            if self.breakFlag:
                break
            if key.endswith('/'):
                self.syncWithOutHave(srcPath + key, dstPath + key, spec, srcRootPath, dstRootPath, firstDst)
            elif self.fileSizeAllowed(srcFiles[key]):
                self.copyFile(srcPath, dstPath, key, srcFiles[key])

    def updateTaskStatus(self):
        """
        所有任务完成后，最终更新任务状态
        """
        # The scanner and copy workers have drained; notifications and stats consume terminal rows only.
        taskList = {2: [], 7: [], -1: []}
        for row in self.finish:
            group = -1 if row['status'] in _OTHER_STATUSES else row['status']
            if group in taskList:
                taskList[group].append(row)
        failOrOtherNum = len(taskList[7]) + len(taskList[-1])
        if getattr(self, 'cancelUnconfirmed', False):
            status = 6
        elif self.timedOut:
            status = 5
        elif self.breakFlag:
            status = 7
        elif self.scanFailed and not taskList[2]:
            status = 6
        else:
            status = 2 if failOrOtherNum == 0 else 3
        taskService.updateJobTaskStatus(
            self.taskId, status, taskList=taskList, createTime=self.createTime,
            silent=getattr(self, 'isRetry', False))


class JobClient:
    def __init__(self, job, isInit=False, runLock=None):
        """
        初始化job
        :param job: {id(新增时不需要), enable, srcPath, dstPath, openlistId, useCacheT, scanIntervalT, useCacheS, scanIntervalS, method, interval, exclude, cron相关}
        """
        addJobId = 0
        if 'enable' not in job:
            job['enable'] = 1
        if 'method' not in job:
            job['method'] = 0
        if 'id' not in job:
            addJobId = jobMapper.addJob(job)
            job = jobMapper.getJobById(addJobId)
        self.jobId = job['id']
        self.job = job
        self.scheduled = None
        self.scheduledJob = None
        self.jobDoing = False
        self.runLock = runLock if runLock is not None else threading.Lock()
        # 正在执行中的作业信息；仅在内存中，不入库，高速读写；执行完毕后批量入库，如果遇到异常终止，不会补偿入库
        # 单项结构 {
        #   'taskId':   所属任务id
        #   'openlistTaskId': openlist任务id
        #   'srcPath':  来源路径
        #   'dstPath':  目标路径
        #   'fileName': 文件名或者文件目录名
        #   'fileSize': 文件大小
        #   'status':   状态 0-等待中，1-运行中，2-成功，3-取消中，4-已取消，5-出错（将重试），
        #               6-失败中，7-已失败，8-等待重试中，9-等待重试回调执行中
        #   'progress': 进度
        #   'errMsg':   失败原因
        # }
        self.currentJobTask = None
        try:
            self.doByTime()
        except Exception as e:
            if addJobId != 0:
                # 仅在初始化和新增任务时删除错误的任务
                logger = logging.getLogger()
                logger.error(G('del_job_course_error').format(json.dumps(self.job)))
                jobMapper.deleteJob(self.jobId)
            raise e

    def doJob(self, lockAcquired=False):
        """
        执行作业
        :return:
        """
        if not lockAcquired and not self.runLock.acquire(False):
            return False
        if self.job['enable'] == 0:
            self.finishRun()
            return False
        self.jobDoing = True
        taskId = None
        logger = logging.getLogger()
        try:
            taskId = jobMapper.addJobTask({
                'jobId': self.jobId,
                'runTime': int(time.time())
            })
            if self.job['enable'] == 0:
                raise Exception("abort")
            try:
                notify_list = notifyService.getNotifyList(True)
                if notify_list:
                    src = (self.job['srcPath'] or '').rstrip('/')
                    dsts = [(p or '').rstrip('/') for p in (self.job['dstPath'] or '').split(':') if p]
                    lines = []
                    if src:
                        lines.append(G('sync_submit_src').format(src))
                    for d in dsts:
                        lines.append(G('sync_submit_dst').format(d))
                    content = "\n".join(lines)
                    title = G('sync_submit_title')
                    for notify in notify_list:
                        if notify.get('onlyFailed'):
                            continue
                        try:
                            notifyService.sendNotify(notify, title, content, False)
                            logger.info(
                                "Sync submit notification sent: jobId=%s, taskId=%s, notifyId=%s",
                                self.jobId, taskId, notify.get('id'))
                        except Exception as e:
                            logger.error(
                                "Sync submit notification failed: jobId=%s, taskId=%s, notifyId=%s, error=%s",
                                self.jobId, taskId, notify.get('id'), str(e))
            except Exception as e:
                logger.error(
                    "Sync submit notification setup failed: jobId=%s, taskId=%s, error=%s",
                    self.jobId, taskId, str(e))
            JobTask(taskId, self)
            return True
        except Exception as e:
            errMsg = G('do_job_err').format(str(e))
            logger.error(errMsg)
            if taskId is not None:
                taskService.updateJobTaskStatus(taskId, 6, errMsg)
            logger.exception(e)
            self.finishRun()
            return False

    def doManual(self):
        """
        手动执行作业
        :return:
        """
        if not self.runLock.acquire(False):
            raise Exception(G('job_running'))
        self.jobDoing = True
        try:
            doJobThread = threading.Thread(target=self.doJob, kwargs={'lockAcquired': True})
            doJobThread.start()
        except Exception:
            self.finishRun()
            raise

    def finishRun(self, task=None):
        """Release the per-job execution lock after a task has fully finalised."""
        if task is None or self.currentJobTask is task:
            self.currentJobTask = None
        else:
            return
        self.jobDoing = False
        if self.runLock.locked():
            try:
                self.runLock.release()
            except RuntimeError:
                pass

    def retryFiles(self, items):
        if not items:
            return {'id': None, 'count': 0}
        if not self.runLock.acquire(False):
            active = self.currentJobTask
            if active is not None and active.isRetry:
                accepted = active.enqueueRetryItems(items)
                if accepted is not None:
                    return {'id': active.taskId, 'count': accepted}
            raise Exception(G('job_running'))
        self.jobDoing = True
        taskId = None
        try:
            if self.job.get('enable') != 1:
                raise ValueError(G('disabled_job_cannot_run'))
            taskId, items = jobMapper.claimRetryItems(self.jobId, items)
            if not items:
                self.finishRun()
                return {'id': None, 'count': 0}
            JobTask(taskId, self, retryItems=items)
            return {'id': taskId, 'count': len(items)}
        except Exception as exc:
            try:
                if taskId is not None:
                    jobMapper.failRetryRun(taskId, str(exc))
                    taskService.updateJobTaskStatus(taskId, 6, str(exc), silent=True)
            finally:
                self.finishRun()
            raise

    def doByTime(self):
        params = {
            'func': self.doJob,
            'misfire_grace_time': 15 * 60,
            'trigger': 'interval' if self.job['isCron'] == 0 else 'cron'
        }
        if self.job['isCron'] == 0:
            interval = self.job['interval']
            if interval is not None and str(interval).strip() != '':
                params['minutes'] = interval
            else:
                raise Exception(G('interval_lost'))
        elif self.job['isCron'] == 1:
            flag = 0
            for item in ['year', 'month', 'day', 'week', 'day_of_week', 'hour', 'minute', 'second', 'start_date',
                         'end_date']:
                if item in self.job and self.job[item] is not None and self.job[item] != '':
                    flag += 1
                    params[item] = self.job[item]
            if flag == 0:
                raise Exception(G('cron_lost'))
        else:
            return
        if self.job['enable'] == 0:
            params['next_run_time'] = None
        self.scheduled = getScheduler()
        self.scheduledJob = self.scheduled.add_job(**params)

    def resumeJob(self):
        """
        恢复作业
        :return:
        """
        if self.scheduledJob is None:
            raise Exception(G('cannot_resume_lost_job'))
        else:
            jobMapper.updateJobEnable(self.jobId, 1)
            self.job['enable'] = 1
            self.scheduledJob.resume()

    def abortJob(self):
        """
        中止作业
        :return:
        """
        if self.currentJobTask:
            self.currentJobTask.requestBreak()

    def stopJob(self, remove=False):
        """
        停止作业（适用于修改enable）
        :param remove: 是否删除作业，否一般用于禁用作业
        :return:
        """
        self.job['enable'] = 0
        if self.currentJobTask:
            self.currentJobTask.requestBreak()
        if remove:
            if self.scheduledJob is not None:
                try:
                    self.scheduledJob.remove()
                except Exception as e:
                    logger = logging.getLogger()
                    logger.warning(G('stop_fail').format(str(e)))
                    logger.exception(e)
                self.scheduledJob = self.scheduled = None
        else:
            if self.scheduledJob is not None:
                try:
                    self.scheduledJob.pause()
                except Exception as e:
                    logger = logging.getLogger()
                    logger.warning(G('disable_fail').format(str(e)))
                    logger.exception(e)
        if not remove:
            jobMapper.updateJobEnable(self.jobId, 0)
            jobMapper.updateJobTaskStatusByStatusAndJobId(self.jobId)
