"""Stage a local mirror conflict without ever unlinking the live destination to make room."""
import ctypes
import hashlib
import logging
import os
import posixpath
import stat
import sys
import uuid
from contextlib import ExitStack, contextmanager, nullcontext

from common.fileFingerprint import fileFingerprint
from service.storage.drivers.base import TransferCancelled
from service.storage.drivers.local import LocalDriver
from service.storage.localAccess import check_entry, _mount_locations


class LocalReplaceConflict(RuntimeError):
    pass


def _rename_new(src_fd, src, dst_fd, dst):
    """Never replace a name created by another writer, including during rollback."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        func, flag = getattr(libc, 'renameatx_np', None), 4  # RENAME_EXCL
    elif sys.platform.startswith('linux'):
        func, flag = getattr(libc, 'renameat2', None), 1  # RENAME_NOREPLACE
    else:
        func = None
    if func is None:
        raise LocalReplaceConflict('The destination does not support no-clobber rename; old data retained.')
    if func(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


@contextmanager
def _directory(fd, name):
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def _token(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _visit(fd, name, relative, expected, boundary, *, remove=False):
    if relative not in expected:
        raise LocalReplaceConflict('Old destination contains an untracked entry: ' + relative)
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    check_entry(info)
    if info.st_dev != os.fstat(fd).st_dev:
        raise LocalReplaceConflict('Refusing to replace across a filesystem boundary')
    wanted = expected[relative]
    directory = stat.S_ISDIR(info.st_mode)
    if isinstance(wanted, dict):  # Original scan, before moving the old root.
        fp = fileFingerprint('local', info.st_dev, info.st_ino, info.st_mtime_ns)
        if (wanted['is_dir'] != directory or (not directory and wanted['size'] != info.st_size)
                or (wanted.get('fingerprint') is not None and wanted['fingerprint'] != fp)):
            raise LocalReplaceConflict('Old destination changed since planning: ' + relative)
    elif (_token(info)[:3] != wanted[:3] or (not directory and _token(info) != wanted)):
        raise LocalReplaceConflict('File identity changed during replacement: ' + relative)
    found = {relative: _token(info)}
    if directory:
        with _directory(fd, name) as child:
            opened = os.fstat(child)
            boundary.check_directory(opened)
            if not os.path.samestat(opened, info):
                raise LocalReplaceConflict('Directory changed while opening it')
            for entry in os.listdir(child):
                found.update(_visit(child, entry, posixpath.join(relative, entry), expected, boundary, remove=remove))
    if remove:
        (os.rmdir if directory else os.unlink)(name, dir_fd=fd)
    return found


class _Cancel:
    def __init__(self, stopped):
        self.stopped = stopped

    def is_set(self):
        return self.stopped()

    def check(self):
        if self.is_set():
            raise TransferCancelled('local replacement cancelled')


def _stage(client, tx, directories, files, created, cancel):
    # Only caller-created, private directories may be used as staging parents.
    # Relative components come from the same validated virtual listing as the job.
    dirs = set(directories)
    if ('' in dirs) == any(not rel for rel, _, _ in files):
        raise LocalReplaceConflict('Incomplete replacement root')
    @contextmanager
    def parent_for(rel):
        parts = rel.split('/') if rel else []
        if any(p in ('', '.', '..') or '\\' in p or '\x00' in p for p in parts):
            raise LocalReplaceConflict('Invalid relative replacement path')
        absolute = ['new', *parts]
        with ExitStack() as stack:
            parent = tx
            for i, name in enumerate(absolute[:-1]):
                parent = stack.enter_context(_directory(parent, name))
                if _token(os.fstat(parent))[:3] != created.get('/'.join(parts[:i]), ())[:3]:
                    raise LocalReplaceConflict('Staging parent changed')
            yield parent, absolute[-1]
    for rel in sorted(dirs, key=lambda p: (p.count('/'), p)):
        cancel.check()
        with parent_for(rel) as (parent, name):
            os.mkdir(name, 0o700, dir_fd=parent)
            created[rel] = _token(os.stat(name, dir_fd=parent, follow_symlinks=False))
    for rel, source, size in files:
        cancel.check()
        mount, src = client.resolve(source)
        if mount.get('driverType') != 'local':
            raise LocalReplaceConflict('Safe conflict replacement requires a plain local source')
        driver = client.getDriver(mount)
        before = driver.file_metadata(src)
        if type(size) is not int or before.get('size') != size:
            raise LocalReplaceConflict('Source size changed since planning')
        with parent_for(rel) as (parent, name):
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, 'w+b') as stream:
            try:
                digest = hashlib.sha256()
                class Sink:
                    def write(self, chunk):
                        digest.update(chunk)
                        return stream.write(chunk)
                driver.download(src, Sink(), cancel=cancel)
                if stream.tell() != size or driver.file_metadata(src) != before:
                    raise LocalReplaceConflict('Source changed while staging')
                stream.seek(0)
                check = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    cancel.check()
                    check.update(chunk)
                if check.digest() != digest.digest():
                    raise LocalReplaceConflict('Staged content failed verification')
            finally:
                stream.flush()
                created[rel] = _token(os.fstat(fd))


def replace_local_conflict(client, old_path, new_path, directories, files, obsolete, cancelled, publish_guard=nullcontext):
    """Replace a single approved subtree, or fail closed; leave a named recovery copy if rollback is blocked."""
    mount, old_rel = client.resolve(old_path)
    new_mount, new_rel = client.resolve(new_path)
    if (os.name != 'posix' or mount is not new_mount or mount.get('driverType') != 'local'
            or '/' in (old_rel, new_rel) or any(client.resolve(src)[0].get('driverType') != 'local' for _, src, _ in files)):
        raise LocalReplaceConflict('Safe conflict replacement is unavailable; old destination retained.')
    driver = client.getDriver(mount)
    if not isinstance(driver, LocalDriver):
        raise LocalReplaceConflict('Safe replacement requires the plain local driver')
    old, new = driver._resolve(old_rel, False), driver._resolve(new_rel, False)
    if old.parent != new.parent:
        raise LocalReplaceConflict('Replacement must stay in the same parent')
    driver.boundary.check(old, subtree=True)
    driver.boundary.check(new, subtree=True)
    if any(point.is_relative_to(old) for point, _, _ in _mount_locations()):
        raise LocalReplaceConflict('Old destination contains another mount')
    cancel = _Cancel(cancelled)
    tx_name = '.ols-mirror-txn-' + uuid.uuid4().hex
    with driver.boundary.directory(old.parent) as parent:
        baseline = _visit(parent, old.name, '', obsolete, driver.boundary)
        if baseline.keys() != obsolete.keys():
            raise LocalReplaceConflict('Old destination entries disappeared')
        if old.name != new.name and new.name in os.listdir(parent):
            raise LocalReplaceConflict('Both spellings already exist; no file was replaced')
        cancel.check()
        os.mkdir(tx_name, 0o700, dir_fd=parent)
        try:
            with _directory(parent, tx_name) as tx:
                created = {}
                try:
                    _stage(client, tx, directories, files, created, cancel)
                    with publish_guard():
                        with driver.boundary.directory(old.parent) as live_parent:
                            if not os.path.samestat(os.fstat(live_parent), os.fstat(parent)):
                                raise LocalReplaceConflict('Destination parent changed during staging')
                        if _visit(tx, 'new', '', created, driver.boundary).keys() != created.keys():
                            raise LocalReplaceConflict('Staged entries disappeared')
                        cancel.check()
                        if _visit(parent, old.name, '', obsolete, driver.boundary) != baseline:
                            raise LocalReplaceConflict('Old destination changed during staging')
                        _rename_new(parent, old.name, tx, 'previous')
                        try:
                            if _visit(tx, 'previous', '', obsolete, driver.boundary) != baseline:
                                raise LocalReplaceConflict('Old destination changed before publish')
                            cancel.check()
                            _rename_new(tx, 'new', parent, new.name)
                        except BaseException:
                            try:
                                _rename_new(tx, 'previous', parent, old.name)
                            except OSError as exc:
                                raise LocalReplaceConflict('Restore the preserved old destination from ' + str(old.parent / tx_name / 'previous')) from exc
                            raise
                    created.clear()  # The verified new root has been published.
                    try:
                        _visit(tx, 'previous', '', baseline, driver.boundary, remove=True)
                    except (ValueError, OSError, LocalReplaceConflict):
                        logging.getLogger().warning('Retained changed backup in %s', old.parent / tx_name)
                finally:
                    if '' in created:
                        try:
                            _visit(tx, 'new', '', created, driver.boundary, remove=True)
                        except (ValueError, OSError, LocalReplaceConflict):
                            logging.getLogger().warning('Retained incomplete staging in %s', old.parent / tx_name)
        finally:
            # Never sweep a recovery directory or recursively delete an unknown entry.
            try:
                os.rmdir(tx_name, dir_fd=parent)
            except OSError:
                logging.getLogger().warning('Inspect reserved local replacement directory: %s', old.parent / tx_name)
            client._invalidatePath(mount, old_rel)
            if new_rel != old_rel:
                client._invalidatePath(mount, new_rel)
