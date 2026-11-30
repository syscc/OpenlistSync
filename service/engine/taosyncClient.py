import hashlib
import logging
import posixpath
import threading
import time
import uuid
from copy import copy
from contextlib import contextmanager, nullcontext
from weakref import WeakSet
from collections import OrderedDict

from common.fileRetryReason import FileRetryError
from common.directoryCache import DirectoryCache, cloud_listing, source_listing
from common.intervalGate import IntervalGate
from mapper import storageMapper
from service.storage.drivers.base import (
    RAPID_UPLOAD,
    TransferCancelled,
    check_cancel,
    child_path,
    normalize_path,
    stream_transfer,
)
from service.storage.localAccess import LocalPathError
from service.storage.pathIdentity import alias_path, mount_path_relation, mount_paths_overlap, virtual_paths_overlap
from service.storage.localAccess import sync_listing
from common.fileFingerprint import contentHashes
from mapper.openlistMapper import validateId
from service.storage.drivers.scanState import ScanState


_mount_refresh_locks = {}
_mount_refresh_locks_guard = threading.Lock()


def _get_mount_refresh_lock(mount_id, auth_version):
    key = (int(mount_id), int(auth_version))
    with _mount_refresh_locks_guard:
        return _mount_refresh_locks.setdefault(key, threading.Lock())


@contextmanager
def _driver_operation():
    # Remote/SDK exceptions may include a signed URL or authorization fields.
    try:
        yield
    except (FileRetryError, TransferCancelled):
        raise
    except FileNotFoundError:
        raise FileNotFoundError('404 storage entry not found') from None
    except IsADirectoryError:
        raise IsADirectoryError('expected a file') from None
    except NotADirectoryError:
        raise NotADirectoryError('expected a directory') from None
    except Exception as exc:
        raise RuntimeError('storage operation failed: ' + type(exc).__name__) from None


class _DigestSink:
    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.hash = hashlib.sha256()
        self.size = 0

    def is_set(self):
        return self.cancelled() if callable(self.cancelled) else self.cancelled is not None and self.cancelled.is_set()

    def write(self, data):
        check_cancel(self)
        self.hash.update(data)
        self.size += len(data)
        return len(data)


class _CopyTask:
    def __init__(self, client, source_path, destination_path, delete_source=False):
        self.client = client
        self.engine_id = client.openlistId
        self.mount_revision = client.mount_revision
        self.id = uuid.uuid4().hex
        self.source_path = source_path
        self.destination_path = destination_path
        self.delete_source = delete_source
        self.state = 0
        self.progress = 0.0
        self.rapid_upload = False
        self.error = ""
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.delete_when_done = False
        self.finished = threading.Event()
        self.quarantined_permits = None
        self.lease = None

    def start(self):
        self.thread = threading.Thread(target=self._run, name="builtin-copy-" + self.id[:8], daemon=True)
        self.thread.start()

    def _report(self, value):
        # Publish the final progress together with the transfer method in _succeed.
        if value >= 1:
            return
        with self.lock:
            self.progress = round(max(0.0, min(1.0, float(value))) * 100, 2)

    def _succeed(self, result=None):
        with self.lock:
            self.rapid_upload = result == RAPID_UPLOAD
            self.progress = 100.0
            self.state = 2

    def _run(self):
        with self.lock:
            self.state = 1
        uncertain = []
        try:
            source_mount, source_relative = self.client.resolve(self.source_path)
            destination_mount, destination_relative = self.client.resolve(self.destination_path)
            source_driver = self.client.getDriver(source_mount)
            destination_driver = self.client.getDriver(destination_mount)
            native_move = getattr(source_driver, "can_move_to", None)
            if self.client.pathsOverlap(self.source_path, self.destination_path):
                raise ValueError('source and destination overlap')
            if self.delete_source:
                if not callable(native_move) or not native_move(destination_driver):
                    raise ValueError('no safe native move for these mounts')
                uncertain.extend(((source_mount, source_relative), (destination_mount, destination_relative)))
                source_driver.move_to(source_relative, destination_driver, destination_relative,
                                      self._report, self.cancel_event)
                self.client._listingChange(source_mount, source_relative, 'delete')
                self.client._invalidatePath(destination_mount, destination_relative)
                uncertain.clear()
                self._succeed()
                return
            metadata = self.client.fileMetadata(source_mount, source_relative)
            size = int(metadata.get("size") or 0)
            uncertain.append((destination_mount, destination_relative))
            if source_mount["id"] == destination_mount["id"]:
                with self.client._scanScope(destination_mount):
                    result = source_driver.copy(
                        source_relative,
                        destination_relative,
                        size=size,
                        progress=self._report,
                        cancel=self.cancel_event,
                        metadata=metadata,
                    )
            else:
                with self.client._scanScope(destination_mount):
                    result = stream_transfer(
                        source_driver,
                        source_relative,
                        destination_driver,
                        destination_relative,
                        size,
                        self._report,
                        self.cancel_event,
                        metadata,
                    )
                self.client._rememberHash(source_mount, source_relative, metadata)
            # Concurrent writes may complete out of order; a completion's size
            # cannot safely certify the object currently stored at this path.
            self.client._listingChange(destination_mount, destination_relative, 'unknown')
            uncertain.clear()
            self._succeed(result if destination_mount['driverType'] == 'aliyun' else None)
        except TransferCancelled:
            with self.lock:
                self.state = 4
                self.error = "transfer cancelled"
        except Exception as exc:
            with self.lock:
                self.state = 7
                # SDK errors can contain credentials or signed download URLs.
                self.error = exc.args if isinstance(exc, FileRetryError) else 'storage transfer failed: ' + type(exc).__name__
        finally:
            for mount, path in uncertain:
                self.client._invalidatePath(mount, path)
            with self.lock:
                delete_when_done = self.delete_when_done
            client, self.client = self.client, None
            try:
                if delete_when_done:
                    client._forgetTask(self.id, self)
                elif self.delete_source:
                    client._trimCloudResults(self.id)
            finally:
                if self.lease is not None:
                    from service.engine import engineService
                    engineService.releaseJobView(self.lease)
                # At this point the terminal state prevents any new quarantine claim.
                try:
                    if self.quarantined_permits is not None:
                        from service.engine import engineService
                        for limit in self.quarantined_permits:
                            limit.release()
                        engineService.releaseQuarantinedJobView(self.engine_id)
                finally:
                    self.finished.set()

    def info(self):
        with self.lock:
            return {
                "id": self.id,
                "name": "copy {} to {}".format(self.source_path, self.destination_path),
                "state": self.state,
                "status": {0: 'pending', 1: 'running'}.get(self.state, 'finished'),
                "progress": self.progress,
                "rapidUpload": self.rapid_upload,
                "error": str(LocalPathError(*self.error)) if isinstance(self.error, tuple) else self.error,
                **({"localError": self.error} if isinstance(self.error, tuple) else {}),
            }

    def cancel(self):
        self.cancel_event.set()

    def retainEngineLeaseUntilFinished(self, permits):
        from service.engine import engineService
        with engineService.engineLock(self.engine_id), self.lock:
            if self.state in (2, 4, 7) or self.finished.is_set():
                return False
            if self.quarantined_permits is None:
                engineService.retainJobView(self.engine_id)
                self.quarantined_permits = tuple(permits)
                permits.clear()  # Transfer ownership from the job to the last remaining writer.
                self.delete_when_done = True
            return True

    def deleteAfterFinish(self):
        with self.lock:
            self.delete_when_done = True
            terminal = self.state in (2, 4, 7)
        if terminal:
            from service.engine import engineService
            tasks, lock = engineService.getBuiltinTaskRegistry(self.engine_id)
            with lock:
                if tasks.get(self.id) is self:
                    tasks.pop(self.id, None)


class BuiltinClient:
    """OpenList job contract over storage mounts; no external OpenList server required."""

    isBuiltin = True

    def __init__(self, engineId, listingCache=None):
        self.openlistId = validateId(engineId)
        self.mount_revision = object()
        self.user = 'OpenListSync'
        self.waitGate = IntervalGate()
        from service.engine import engineService
        self.tasks, self.tasks_lock = engineService.getBuiltinTaskRegistry(self.openlistId)
        self.mounts = {}
        self.hash_cache = OrderedDict()
        self.hash_cache_lock = threading.Lock()
        self.cache_views = WeakSet([self])
        self.views_lock = threading.Lock()
        rows = storageMapper.getMountList(self.openlistId)
        # Legacy/injected providers without the cache schema keep a client-local cache.
        self.listings = (listingCache if listingCache is not None and all('cacheEpoch' in r for r in rows)
                         else DirectoryCache())
        by_id = {}
        self.mounts_by_id = by_id
        # Load the physical drivers first. A filter shares its backing driver's
        # credentials, connections and locks regardless of database row order.
        for row in sorted(rows, key=lambda row: row['driverType'] == 'crypt'):
            mount_id = int(row["id"])
            auth_version = int(row.get("authVersion") or 1)

            def save_config(
                config,
                expected_tokens=None,
                current_id=mount_id,
                current_auth_version=auth_version,
            ):
                from service.storage import storageService
                return storageService.updateMountConfig(
                    current_id,
                    current_auth_version,
                    config,
                    expectedTokens=expected_tokens,
                )

            def load_config(current_id=mount_id):
                return storageMapper.getMountById(current_id)

            row = dict(row)
            try:
                config = row['config']
                if row['driverType'] == 'crypt':
                    from service.storage.drivers.crypt import CryptDriver
                    from service.storage.mountConfig import getMountEncryptionKey
                    target = by_id.get(config['target_mount_id'])
                    if target is None or target['driverType'] == 'crypt':
                        raise ValueError('encryption target directory is unavailable')
                    row['driver'] = CryptDriver(self.getDriver(target), config['target_path'],
                                                getMountEncryptionKey(config), config['encrypt_dir_names'],
                                                namespace_id=(self.openlistId, target['id']))
                else:
                    from service.storage.factory import createDriver
                    row['driver'] = createDriver(
                        row['driverType'], config, save_config=save_config, load_config=load_config,
                        refresh_lock=_get_mount_refresh_lock(mount_id, auth_version), auth_version=auth_version,
                    )
                row["driverError"] = ""
            except Exception as exc:
                # Keep a bad/offline mount visible and repairable without
                # preventing healthy mounts from being used.
                row["driver"] = None
                row["driverError"] = exc.args if isinstance(exc, LocalPathError) else type(exc).__name__
            self.mounts[row["name"]] = row
            by_id[mount_id] = row

    def forSync(self):
        # Keep credentials, connections, task registry and driver locks shared,
        # while raw cloud identities belong to this run alone.
        client = copy(self)
        client.scan_states = {mount['id']: ScanState() for mount in self.mounts.values()
                              if mount['driverType'] == 'aliyun' and mount.get('driver') is not None}
        client.sync_view = True
        with self.views_lock:
            self.cache_views.add(client)
        return client

    def _scanScope(self, mount):
        if mount['driverType'] == 'crypt':
            backing = self.getDriver(mount).backing
            state = getattr(self, 'scan_states', {}).get(mount['config']['target_mount_id'])
            if state is not None:
                return backing.scan_scope(state)
            return nullcontext()
        state = getattr(self, 'scan_states', {}).get(mount['id'])
        if state is not None:
            return self.getDriver(mount).scan_scope(state)
        return nullcontext()

    def _invalidateScanPath(self, mount, path):
        if mount['driverType'] == 'crypt':
            config = mount['config']
            state = getattr(self, 'scan_states', {}).get(config['target_mount_id'])
            if state is not None:
                state.invalidate(config['target_path'])
            return
        state = getattr(self, 'scan_states', {}).get(mount['id'])
        if state is not None:
            state.invalidate(posixpath.dirname(path) or '/')

    def mountPathsOverlap(self, firstPath, secondPath):
        return mount_paths_overlap(self.mounts, firstPath, secondPath)

    def movePathsOverlap(self, firstPath, secondPath):
        overlap = mount_path_relation(self.mounts, firstPath, secondPath)
        if overlap is None:
            raise FileRetryError('move_identity_unverified')
        return overlap

    def pathsOverlap(self, firstPath, secondPath):
        return (
            virtual_paths_overlap(firstPath, secondPath, case_sensitive=True)
            or self.mountPathsOverlap(firstPath, secondPath)
        )

    def copyLimiterForPath(self, dstDir):
        from service.engine.engineService import getMountCopyLimiter
        mount, _ = self.resolve(dstDir)
        return getMountCopyLimiter(mount['id'])

    def checkWait(self, path, scanInterval=0):
        if not scanInterval:
            return
        normalized = normalize_path(path)
        root = normalized.strip("/").split("/", 1)[0] if normalized != "/" else "/"
        self.waitGate.wait(root, scanInterval)

    def resolve(self, path):
        normalized = normalize_path(path, allow_root=False)
        parts = normalized.strip("/").split("/")
        mount = self.mounts.get(parts[0])
        if mount is None:
            raise FileNotFoundError("storage directory not found: " + parts[0])
        relative = "/" + "/".join(parts[1:]) if len(parts) > 1 else "/"
        return mount, relative

    @staticmethod
    def getDriver(mount):
        driver = mount.get("driver")
        if driver is None:
            detail = mount.get("driverError") or "driver could not be initialized"
            if isinstance(detail, tuple):
                raise LocalPathError(*detail)
            raise RuntimeError(
                "storage directory '{}' is unavailable: {}".format(
                    mount.get("name", ""), detail
                )
            )
        return driver

    def _invalidatePath(self, mount, path):
        self._listingChange(mount, path, 'unknown')

    def _listingChange(self, mount, path, kind, size=None):
        # A failed cache update must not turn a committed driver operation into a retry.
        try:
            self._reconcileListings(mount, path, kind, size)
        except Exception:
            # Disable reuse until the affected rows can be discarded. Never log SDK/config details.
            cache = getattr(self, 'listings', None)
            if cache is not None:
                cache.quarantine(self.mounts.values())
            logging.getLogger(__name__).warning('Directory cache maintenance failed; bypassing stale listings')

    def _reconcileListings(self, mount, path, kind, size):
        changes = [(mount, path, kind)] if mount.get('id') is not None else []
        with self.views_lock:
            views = list(self.cache_views)
        for other in self.mounts.values():
            if other['id'] == mount.get('id'):
                continue
            if 'crypt' in (mount['driverType'], other['driverType']):
                raw = self.mounts_by_id[mount['config']['target_mount_id']] if mount['driverType'] == 'crypt' else mount
                physical = mount['config']['target_path'] if raw is not mount else path
                target = self.mounts_by_id[other['config']['target_mount_id']] if other['driverType'] == 'crypt' else other
                mapped = alias_path(raw, physical, target)
                if mapped is not None and (other is target or virtual_paths_overlap(mapped, other['config']['target_path'], False)):
                    changes.append((other, mapped if other is target else '/', 'unknown'))
                continue
            mapped = alias_path(mount, path, other)
            if mapped is not None:
                changes.append((other, mapped, 'unknown'))
        for row, relative, change in changes:
            for view in views:
                view._invalidateScanPath(row, relative)
            self.listings.change(row, relative, change, size)

    def _entries(self, path, useCache=0, scanInterval=0):
        normalized = normalize_path(path)
        if normalized == "/":
            return [{"name": name, "is_dir": True, "size": None} for name in sorted(self.mounts)]
        mount, relative = self.resolve(normalized)
        driver = self.getDriver(mount)
        strict = getattr(self, 'sync_view', False)
        if int(useCache or 0) == 1:
            cached = self.listings.read(mount, relative, strict, source_listing.get())
            if cached is not None:
                return cached
        self.checkWait(normalized, scanInterval)
        with self.listings.scan(mount, relative) as revision:
            collector = {}
            identity_token = cloud_listing.set(collector)
            token = sync_listing.set(strict)
            try:
                with _driver_operation(), self._scanScope(mount):
                    entries = driver.list(relative, details=True)
                names = set()
                for item in entries:
                    name = item['name']
                    if not isinstance(name, str) or name in names:
                        raise ValueError('invalid or duplicate storage entry name')
                    child_path(normalized, name)
                    self._detail(item, mount['driverType'])
                    names.add(name)
                self.listings.record(mount, relative, entries, strict, revision, collector.get('identity')
                                     if mount['driverType'] == 'aliyun' else None)
            except Exception:
                self._invalidatePath(mount, relative)
                raise
            finally:
                sync_listing.reset(token)
                cloud_listing.reset(identity_token)
        return entries

    def fileListApi(self, path, useCache=0, scanInterval=0, spec=None, rootPath=None):
        details = self.fileListDetailApi(
            path, useCache, scanInterval, spec, rootPath
        )
        return {
            name: {} if detail['is_dir'] else detail['size']
            for name, detail in details.items()
        }

    @staticmethod
    def _detail(item, driver_type=None):
        is_dir = bool(item['is_dir'])
        size = None if is_dir else item['size']
        if not is_dir and (type(size) is not int or size < 0):
            raise ValueError('storage driver reported an invalid file size')
        hashes = contentHashes(item) if driver_type == 'aliyun' and not is_dir else {}
        return {'is_dir': is_dir, 'size': size, 'fingerprint': item.get('fingerprint'),
                'contentHashes': hashes, **hashes,
                **({'modified': item['modified_at']} if item.get('modified_at') is not None else {})}

    def fileInfo(self, path):
        normalized = normalize_path(path)
        if normalized == '/':
            return self._detail({'is_dir': True})
        mount, relative = self.resolve(normalized)
        driver = self.getDriver(mount)
        if relative == '/':
            with _driver_operation():
                driver.list('/')  # Do not report an offline mount as verified.
            return self._detail({'is_dir': True})
        try:
            # No run-local scan scope or entry cache for a final verification.
            with _driver_operation():
                item = driver.file_metadata(relative)
        except IsADirectoryError:
            item = {'is_dir': True}
        except FileNotFoundError:
            # Some drivers expose directory metadata only in their parent listing.
            parent, name = posixpath.split(relative)
            with _driver_operation():
                matches = driver.list_filtered(parent or '/', lambda n, _: n == name, details=True)
            if not matches:
                raise FileNotFoundError('404 storage entry not found') from None
            if len(matches) != 1:
                raise ValueError('ambiguous storage entry')
            item = matches[0]
        return self._detail(item, mount['driverType'])

    def pathExists(self, path, isDir=None):
        info = self.fileInfo(path)
        return isDir is None or info['is_dir'] == bool(isDir)

    def contentDigest(self, path, cancelled=None):
        """Stream a fresh plaintext SHA-256 only when requested by move verification."""
        mount, relative = self.resolve(path)
        driver = self.getDriver(mount)
        sink = _DigestSink(cancelled)
        check_cancel(sink)
        before = self.fileInfo(path)
        if before['is_dir']:
            raise IsADirectoryError(path)
        with _driver_operation():
            driver.download(relative, sink, cancel=sink)
        check_cancel(sink)
        if sink.size != before['size'] or self.fileInfo(path) != before:
            raise IOError('file changed during digest verification')
        check_cancel(sink)
        return sink.hash.hexdigest()

    def fileListDetailApi(self, path, useCache=0, scanInterval=0, spec=None, rootPath=None):
        """Return driver metadata without changing fileListApi's legacy shape."""
        entries = self._entries(path, useCache, scanInterval)
        driver_type = self.resolve(path)[0]['driverType'] if normalize_path(path) != '/' else None
        result = {item['name'] + ('/' if item['is_dir'] else ''): self._detail(item, driver_type)
                  for item in entries}
        if spec and result:
            rootPath = rootPath or path
            current = normalize_path(path)
            root = normalize_path(rootPath)
            if current == root:
                relative = ""
            elif current.startswith(root.rstrip("/") + "/"):
                relative = current[len(root.rstrip("/")) + 1:] + "/"
            else:
                relative = current.lstrip("/") + "/"
            result = {name: detail for name, detail in result.items() if not spec.match_file(relative + name)}
        return result

    def filePathList(self, path):
        return [{"path": item["name"]} for item in self._entries(path, 0) if item["is_dir"]]

    def allFileList(self, path, useCache=0, scanInterval=0, spec=None, rootPath=None):
        rootPath = rootPath or path
        result = self.fileListApi(path, useCache, scanInterval, spec, rootPath)
        for name in list(result.keys()):
            if name.endswith("/"):
                result[name] = self.allFileList(
                    normalize_path(path).rstrip("/") + "/" + name,
                    useCache,
                    scanInterval,
                    spec,
                    rootPath,
                )
        return result

    def mkdir(self, path, scanInterval=0):
        from service.engine import engineService
        engineService.requireNotQuarantined(self.openlistId)
        self.checkWait(path, scanInterval)
        normalized = normalize_path(path)
        mount, relative = self.resolve(normalized)
        if relative != "/":
            succeeded = False
            try:
                with _driver_operation(), self._scanScope(mount):
                    self.getDriver(mount).mkdir(relative)
                succeeded = True
            finally:
                self._listingChange(mount, relative, 'directory' if succeeded else 'unknown')

    def rmdirIfEmpty(self, virtual_path):
        from service.engine import engineService
        engineService.requireNotQuarantined(self.openlistId)
        mount, relative = self.resolve(virtual_path)  # rejects the virtual root
        if relative == '/':
            raise ValueError('a mounted storage root cannot be removed')
        rmdir = getattr(self.getDriver(mount), 'rmdir_if_empty', None)
        if not callable(rmdir):
            return False
        try:
            with _driver_operation():
                try:
                    removed = rmdir(relative)
                except NotImplementedError:
                    return False
                return removed is True
        finally:
            self._invalidatePath(mount, relative)

    def deleteFile(self, path, names, scanInterval=0):
        from service.engine import engineService
        engineService.requireNotQuarantined(self.openlistId)
        self.checkWait(path, scanInterval)
        for name in names:
            full_path = child_path(path, name)
            mount, relative = self.resolve(full_path)
            if relative == "/":
                raise ValueError("a mounted storage root cannot be deleted by a job")
            try:
                with _driver_operation():
                    self.getDriver(mount).delete_file(relative)
            except FileNotFoundError:
                # Source-snapshot retries may repeat a delete that already
                # succeeded for another target before a later operation failed.
                pass
            except Exception:
                self._invalidatePath(mount, relative)
                raise
            self._listingChange(mount, relative, 'delete')

    def fileSize(self, mount, relative):
        return int(self.fileMetadata(mount, relative).get("size") or 0)

    def fileMetadata(self, mount, relative):
        metadata = self.getDriver(mount).file_metadata(relative)
        key = self._hashKey(mount, relative, metadata)
        with self.hash_cache_lock:
            cached = self.hash_cache.get(key) if key is not None else None
            if cached and time.monotonic() - cached[0] < 600:
                if not metadata.get("sha1"):
                    metadata["sha1"] = cached[1]
                self.hash_cache.move_to_end(key)
        return metadata

    @staticmethod
    def _hashKey(mount, relative, metadata):
        fingerprint = metadata.get("fingerprint")
        return (mount["id"], relative, metadata.get("size"), fingerprint) if fingerprint else None

    def _rememberHash(self, mount, relative, metadata):
        key = self._hashKey(mount, relative, metadata)
        if key is None or not metadata.get("sha1"):
            return
        with self.hash_cache_lock:
            self.hash_cache[key] = (time.monotonic(), metadata["sha1"])
            self.hash_cache.move_to_end(key)
            while len(self.hash_cache) > 512:
                self.hash_cache.popitem(last=False)

    def copyFile(self, srcDir, dstDir, name):
        return self._startCopyTask(srcDir, dstDir, name, delete_source=False)

    def _startCopyTask(self, srcDir, dstDir, name, delete_source):
        from service.engine import engineService
        source = child_path(srcDir, name)
        destination = child_path(dstDir, name)
        task = _CopyTask(self, source, destination, delete_source=delete_source)
        with engineService.engineLock(self.openlistId):
            engineService.requireNotQuarantined(self.openlistId)
            with self.tasks_lock:
                self.tasks[task.id] = task
            try:
                task.start()
            except Exception:
                with self.tasks_lock:
                    self.tasks.pop(task.id, None)
                raise
        return task.id

    def moveFile(self, srcDir, dstDir, name):
        return self.relocateFile(child_path(srcDir, name), child_path(dstDir, name))

    def relocateFile(self, source, destination):
        return self._startLeasedTransfer(normalize_path(source, allow_root=False),
                                         normalize_path(destination, allow_root=False), True)

    def _startLeasedTransfer(self, source, destination, move, previous=None):
        from service.engine import engineService

        current = engineService.acquireCloudClient(self.openlistId)
        try:
            if (current.mount_revision is not self.mount_revision or
                    (previous is not None and previous.mount_revision is not self.mount_revision)):
                raise ValueError('mounts changed; select the files again')
            if move:
                src, source_rel = current.resolve(source)
                dst, target_rel = current.resolve(destination)
                if src['driverType'] != 'aliyun' or dst['driverType'] != 'aliyun' or '/' in (source_rel, target_rel):
                    raise ValueError('cloud operations require a path below an Aliyun storage root')
                with _driver_operation():
                    same_drive = current.getDriver(src).can_move_to(current.getDriver(dst))
                if not same_drive:
                    raise ValueError('cloud moves require the same Aliyun drive')
            task = _CopyTask(self, source, destination, delete_source=move)
            task.lease = self.openlistId
            if previous is not None:
                task.id = previous.id
            with engineService.engineLock(self.openlistId):
                engineService.requireNotQuarantined(self.openlistId)
                with self.tasks_lock:
                    if self.tasks.get(task.id) is not previous:
                        raise ValueError('task already retried or forgotten')
                    self.tasks[task.id] = task
                try:
                    task.start()
                except Exception:
                    with self.tasks_lock:
                        if previous is None:
                            self.tasks.pop(task.id, None)
                        else:
                            self.tasks[task.id] = previous
                    raise
        except Exception:
            engineService.releaseJobView(self.openlistId)
            raise
        return task.id

    def _trimCloudResults(self, completing):
        with self.tasks_lock:
            # Do not evict a sync job's unconsumed results or an active cloud operation.
            completed = [tid for tid, item in self.tasks.items() if item.delete_source
                         and (tid == completing or item.finished.is_set())]
            for tid in completed[:-512]:
                self.tasks.pop(tid)

    def renameFile(self, path, name):
        return self.relocateFile(path, child_path(posixpath.dirname(normalize_path(path)), name))

    def _forgetTask(self, taskId, expected=None):
        with self.tasks_lock:
            current = self.tasks.get(str(taskId))
            if expected is None or current is expected:
                self.tasks.pop(str(taskId), None)

    def _task(self, taskId):
        with self.tasks_lock:
            task = self.tasks.get(str(taskId))
        if task is None:
            raise FileNotFoundError("404 internal copy task not found")
        return task

    def taskInfo(self, taskId):
        return self._task(taskId).info()

    def quarantineIfRunning(self, taskId, permits):
        return self._task(taskId).retainEngineLeaseUntilFinished(permits)

    def waitTask(self, taskId, timeout):
        """Block until the copy task finishes or the timeout elapses."""
        with self.tasks_lock:
            task = self.tasks.get(str(taskId))
        if task is not None:
            task.finished.wait(timeout)

    def copyTaskDone(self):
        with self.tasks_lock:
            tasks = list(self.tasks.values())
        return [task.info() for task in tasks if task.info()["state"] in (2, 4, 7)]

    def copyTaskUnDone(self):
        with self.tasks_lock:
            tasks = list(self.tasks.values())
        return [task.info() for task in tasks if task.info()["state"] not in (2, 4, 7)]

    def copyTaskRetry(self, taskId):
        old = self._task(taskId)
        if old.info()['state'] not in (4, 7) or not old.finished.is_set():
            raise ValueError('only finished failed or cancelled tasks can be retried')
        self._startLeasedTransfer(old.source_path, old.destination_path, old.delete_source, old)

    def copyTaskClearSucceeded(self):
        with self.tasks_lock:
            for taskId in [key for key, task in self.tasks.items() if task.info()["state"] == 2]:
                del self.tasks[taskId]

    def copyTaskDelete(self, taskId):
        task = self._task(taskId)
        if task.info()["state"] not in (2, 4, 7):
            task.cancel()
            task.deleteAfterFinish()
            return
        self._forgetTask(taskId)

    def copyTaskCancel(self, taskId):
        self._task(taskId).cancel()
