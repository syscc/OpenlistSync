"""Client registry and resizable copy admission limits; no optional drivers at startup."""
import threading

from mapper import openlistMapper, storageMapper
from mapper.openlistMapper import validateId
from service.openlist.openlistClient import OpenListClient


clientList = {}
clientLock = threading.Lock()
engineLocks = {}
copyLimiters = {}
activeRuns = {}
quarantinedEngines = {}
builtinTasks = {}
retiredClients = {}


def acquireJobView(engineId, lookup):
    engineId = validateId(engineId)
    with engineLock(engineId):
        requireNotQuarantined(engineId)
        client = lookup(engineId)
        view = client.forSync() if getattr(client, 'isBuiltin', False) is True else client
        activeRuns[engineId] = activeRuns.get(engineId, 0) + 1
        return view, engineId


def getBuiltinTaskRegistry(engineId):
    engineId = validateId(engineId)
    with clientLock:
        if engineId not in builtinTasks:
            builtinTasks[engineId] = ({}, threading.Lock())
        return builtinTasks[engineId]


def acquireCloudClient(engineId):
    """Bind a standalone transfer to the current mounts before releasing the edit lock."""
    engineId = validateId(engineId)
    with engineLock(engineId):
        requireNotQuarantined(engineId)
        client = getClientById(engineId)
        if getattr(client, 'isBuiltin', False) is not True:
            raise ValueError('cloud operations require the built-in engine')
        activeRuns[engineId] = activeRuns.get(engineId, 0) + 1
        return client


def releaseJobView(engineId):
    if engineId is not None:
        with engineLock(engineId):
            activeRuns[engineId] -= 1
            if not activeRuns[engineId]:
                del activeRuns[engineId]
                for client in retiredClients.pop(engineId, ()):
                    close = getattr(client, 'close', None)
                    if close is not None:
                        close()


def requireNotQuarantined(engineId):
    engineId = validateId(engineId)
    with engineLock(engineId):
        if quarantinedEngines.get(engineId):
            raise ValueError('storage engine is quarantined by an unconfirmed cancellation')


def retainJobView(engineId):
    """Add an engine lease and block new conflicting work until the writer exits."""
    engineId = validateId(engineId)
    with engineLock(engineId):
        quarantinedEngines[engineId] = quarantinedEngines.get(engineId, 0) + 1
        activeRuns[engineId] = activeRuns.get(engineId, 0) + 1


def releaseQuarantinedJobView(engineId):
    engineId = validateId(engineId)
    with engineLock(engineId):
        count = quarantinedEngines.get(engineId, 0)
        if count:
            if count == 1:
                del quarantinedEngines[engineId]
            else:
                quarantinedEngines[engineId] = count - 1
            releaseJobView(engineId)


def requireIdle(engineId):
    # Caller holds engineLock through commit and cache invalidation.
    if activeRuns.get(engineId):
        raise ValueError('storage configuration is in use by a running job')


class CopyLimiter:
    def __init__(self, limit):
        self.limit = limit
        self.active = 0
        self.lock = threading.Lock()

    def tryAcquire(self):
        with self.lock:
            if self.active >= self.limit:
                return False
            self.active += 1
            return True

    def release(self):
        with self.lock:
            if self.active:
                self.active -= 1

    def resize(self, value, persist):
        with self.lock:
            if persist is not None:
                persist()
            self.limit = value


def validateCopyConcurrency(value):
    if type(value) is not int and not (isinstance(value, str) and value.isascii() and value.isdecimal()):
        raise ValueError('copy concurrency must be an integer between 1 and 100')
    value = int(value)
    if not 1 <= value <= 100:
        raise ValueError('copy concurrency must be an integer between 1 and 100')
    return value


def engineLock(engineId):
    with clientLock:
        return engineLocks.setdefault(validateId(engineId), threading.RLock())


def getCopyLimiter(engineId):
    engineId = validateId(engineId)
    with engineLock(engineId):
        if engineId not in copyLimiters:
            row = openlistMapper.requireExternal(openlistMapper.getOpenlistById(engineId))
            copyLimiters[engineId] = CopyLimiter(validateCopyConcurrency(row['copyConcurrency']))
        return copyLimiters[engineId]


def getMountCopyLimiter(mountId):
    mountId = validateId(mountId)
    key = ('mount', mountId)
    with clientLock:
        if key not in copyLimiters:
            mount = storageMapper.getMountById(mountId)
            copyLimiters[key] = CopyLimiter(validateCopyConcurrency(mount['copyConcurrency']))
        return copyLimiters[key]


def updateMountCopyConcurrency(mountId, value, persist=None):
    value = validateCopyConcurrency(value)
    getMountCopyLimiter(mountId).resize(value, persist)


def updateCopyConcurrency(engineId, value):
    value = validateCopyConcurrency(value)
    engineId = validateId(engineId)
    with engineLock(engineId):
        getCopyLimiter(engineId).resize(value, lambda: openlistMapper.updateCopyConcurrency(engineId, value))


def getClientById(engineId):
    engineId = validateId(engineId)
    with engineLock(engineId):
        if engineId not in clientList:
            row = openlistMapper.getOpenlistById(engineId)
            if (row.get('engineType'), row.get('systemKey'), row.get('protected')) == ('builtin', 'builtin', 1):
                from service.engine.taosyncClient import BuiltinClient
                from common.directoryCache import storedListings
                client = BuiltinClient(engineId, listingCache=storedListings)
            else:
                openlistMapper.requireExternal(row)
                client = OpenListClient(row['url'], row['token'], engineId)
            clientList[engineId] = client
        return clientList[engineId]


def replaceClient(engineId, client):
    engineId = validateId(engineId)
    with engineLock(engineId):
        old = clientList.get(engineId)
        clientList[engineId] = client
        _retireClient(engineId, old)


def _retireClient(engineId, client):
    if client is None:
        return
    if activeRuns.get(engineId):
        retiredClients.setdefault(engineId, []).append(client)
        return
    close = getattr(client, 'close', None)
    if close is not None:
        close()


def invalidateClient(engineId):
    engineId = validateId(engineId)
    with engineLock(engineId):
        _retireClient(engineId, clientList.pop(engineId, None))


def getChildPath(engineId, path):
    return getClientById(engineId).filePathList(path)
