import errno
import ntpath
import stat
import threading
from contextlib import closing, contextmanager
from functools import wraps

from common.fileFingerprint import fileFingerprint

from .base import StorageDriver, check_cancel, normalize_path, transfer_temp_name


_STATUS_NO_SUCH_FILE = 0xC000000F  # Some smbprotocol versions leave its errno at 0.


def _smb_operation(operation):
    @wraps(operation)
    def wrapped(self, *args, **kwargs):
        with self._connection():
            return operation(self, *args, **kwargs)

    return wrapped


class SmbDriver(StorageDriver):
    driver_type = "smb"
    supports_random_read = True
    _MAX_IDLE_CONNECTIONS = 4

    def __init__(self, config):
        self.server = str(config.get("host") or config.get("server") or "").strip()
        self.share = str(config.get("share") or "").strip().strip("\\/")
        if not self.server or not self.share:
            raise ValueError("SMB host and share are required")
        if any(char in self.server for char in "\\/\x00") or any(
            part in (".", "..") for part in self.share.replace("/", "\\").split("\\")
        ) or "\\" in self.share or "/" in self.share:
            raise ValueError("invalid SMB host or share")
        self.port = int(config.get("port") or 445)
        username = str(config.get("username") or "")
        domain = str(config.get("domain") or "").strip()
        self.username = f"{domain}\\{username}" if domain and username and "\\" not in username else username
        self.password = str(config.get("password") or "")
        root = str(config.get("root_path") or "").replace("/", "\\").strip("\\")
        if any(part in (".", "..") for part in root.split("\\") if part):
            raise ValueError("SMB root_path cannot contain dot segments")
        self.root = "\\\\{}\\{}".format(self.server, self.share)
        if root:
            self.root += "\\" + root
        # A credit window belongs to a connection. Lease it to one operation
        # so scans and transfers cannot exhaust each other's credits.
        self._connection_local = threading.local()
        self._pool_lock = threading.Lock()
        self._idle_connections = []
        self._pool_generation = 0

    @contextmanager
    def _connection(self):
        if getattr(self._connection_local, "cache", None) is not None:
            yield
            return
        with self._pool_lock:
            cache = self._idle_connections.pop() if self._idle_connections else {}
            generation = self._pool_generation
        self._connection_local.cache = cache
        reusable = False
        try:
            yield
            reusable = True
        finally:
            del self._connection_local.cache
            with self._pool_lock:
                if (
                    reusable
                    and generation == self._pool_generation
                    and len(self._idle_connections) < self._MAX_IDLE_CONNECTIONS
                ):
                    self._idle_connections.append(cache)
                    cache = None
            if cache is not None:
                self._close_cache(cache)

    @staticmethod
    def _close_cache(cache):
        for connection in list(cache.values()):
            try:
                # Logoff is another credit-consuming request and may fail on
                # the exhausted connection we are trying to dispose of.
                connection.disconnect(close=False)
            except Exception:
                pass
        cache.clear()

    def _connection_kwargs(self):
        kwargs = {"port": self.port, "connection_cache": self._connection_local.cache}
        if self.username:
            kwargs["username"] = self.username
            kwargs["password"] = self.password
        return kwargs

    def _client(self):
        try:
            import smbclient
        except ImportError as exc:
            raise RuntimeError("SMB support requires the smbprotocol package") from exc
        session = smbclient.register_session(self.server, **self._connection_kwargs())
        connection = session.connection
        with connection.sequence_lock:
            available = connection.sequence_window["high"] - connection.sequence_window["low"]
        if available == 0:
            self._close_cache(self._connection_local.cache)
            session = smbclient.register_session(self.server, **self._connection_kwargs())
            connection = session.connection
            with connection.sequence_lock:
                available = connection.sequence_window["high"] - connection.sequence_window["low"]
        if 0 < available < 3:
            # smbclient.stat() compounds CREATE, QUERY_INFO and CLOSE.
            connection.echo(sid=session.session_id, credit_request=64)
        return smbclient

    def close(self):
        with self._pool_lock:
            caches = self._idle_connections
            self._idle_connections = []
            self._pool_generation += 1
        for cache in caches:
            self._close_cache(cache)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _remote(self, path, allow_root=True):
        path = normalize_path(path, allow_root=allow_root)
        relative = path.lstrip("/").replace("/", "\\")
        remote = ntpath.normpath(ntpath.join(self.root, relative))
        root_lower = self.root.rstrip("\\").casefold()
        remote_lower = remote.casefold()
        if remote_lower != root_lower and not remote_lower.startswith(root_lower + "\\"):
            raise ValueError("path escapes SMB root")
        return remote

    @staticmethod
    def _entry_is_reparse(entry):
        attributes = getattr(getattr(entry, "smb_info", None), "file_attributes", 0)
        return bool(attributes & 0x400) or bool(
            getattr(entry, "is_symlink", lambda: False)()
        )

    def _stat(self, client, remote):
        try:
            return client.stat(remote, follow_symlinks=False, **self._connection_kwargs())
        except OSError as exc:
            missing = exc.errno == errno.ENOENT or getattr(exc, "ntstatus", None) == _STATUS_NO_SUCH_FILE
            if missing and not isinstance(exc, FileNotFoundError):
                raise FileNotFoundError(errno.ENOENT, exc.strerror, remote) from exc
            raise

    def _assert_no_reparse(self, client, remote, allow_missing=False):
        """Reject SMB symbolic links/junctions before following them."""
        root = self.root.rstrip("\\")
        relative = remote[len(root):].strip("\\")
        current = root
        for part in relative.split("\\") if relative else []:
            current = current + "\\" + part
            try:
                info = self._stat(client, current)
            except FileNotFoundError:
                if allow_missing:
                    return
                raise
            if getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("SMB symbolic links and reparse points are not supported")

    def list(self, path, details=False):
        return self.list_filtered(path, None, details)

    @_smb_operation
    def list_filtered(self, path, include, details=False):
        client = self._client()
        remote = self._remote(path)
        self._assert_no_reparse(client, remote)
        result = []
        # 1.16 returns a generator, 1.17 a context-manager iterator. Both implement close().
        with closing(client.scandir(remote, **self._connection_kwargs())) as entries:
            for entry in entries:
                if self._entry_is_reparse(entry):
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                # stat reopens the path. A concurrent publish can already have
                # renamed a staging file that the encrypted view never needs.
                if include is not None and not include(entry.name, is_dir):
                    continue
                # SMBDirEntry.stat() reopens the path without the mount's port.
                info = self._stat(client, ntpath.join(remote, entry.name))
                size = None if is_dir else info.st_size
                mtime_ns = getattr(info, "st_mtime_ns", None)
                if mtime_ns is None and getattr(info, "st_mtime", None) is not None:
                    mtime_ns = int(info.st_mtime * 1_000_000_000)
                item = {
                    "name": entry.name,
                    "is_dir": is_dir,
                    "size": size,
                }
                if details:
                    item["modified_at"] = getattr(info, "st_mtime", None)
                    # smbclient maps SMB creation_time to st_ctime on every OS.
                    item["created_at"] = getattr(info, "st_ctime", None)
                    item["fingerprint"] = fileFingerprint(
                        "smb", getattr(info, "st_ino", None), mtime_ns
                    )
                result.append(item)
        result.sort(key=lambda x: (not x["is_dir"], x["name"].casefold()))
        return result

    @_smb_operation
    def file_metadata(self, path):
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        info = self._stat(client, remote)
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(path)
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("SMB special files and reparse points are not supported")
        mtime_ns = getattr(info, "st_mtime_ns", None)
        if mtime_ns is None and getattr(info, "st_mtime", None) is not None:
            mtime_ns = int(info.st_mtime * 1_000_000_000)
        return {
            "name": ntpath.basename(remote), "is_dir": False, "size": info.st_size,
            "modified_at": getattr(info, "st_mtime", None),
            "created_at": getattr(info, "st_ctime", None),
            "fingerprint": fileFingerprint("smb", getattr(info, "st_ino", None), mtime_ns),
        }

    @_smb_operation
    def mkdir(self, path):
        client = self._client()
        remote = self._remote(path)
        self._assert_no_reparse(client, remote, allow_missing=True)
        client.makedirs(remote, exist_ok=True, **self._connection_kwargs())

    @_smb_operation
    def delete(self, path):
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        self._delete(client, remote)

    @_smb_operation
    def delete_file(self, path):
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        if not stat.S_ISREG(self._stat(client, remote).st_mode):
            raise ValueError('expected a regular SMB file')
        client.remove(remote, **self._connection_kwargs())

    @_smb_operation
    def rmdir_if_empty(self, path):
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        if not stat.S_ISDIR(self._stat(client, remote).st_mode):
            raise NotADirectoryError(path)
        try:
            client.rmdir(remote, **self._connection_kwargs())
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return False
            raise
        return True

    def _delete(self, client, remote):
        kwargs = self._connection_kwargs()
        self._assert_no_reparse(client, remote)
        info = self._stat(client, remote)
        if not stat.S_ISDIR(info.st_mode):
            client.remove(remote, **kwargs)
            return
        with closing(client.scandir(remote, **kwargs)) as entries:
            children = []
            for entry in entries:
                if self._entry_is_reparse(entry):
                    raise ValueError("SMB symbolic links and reparse points are not supported")
                children.append((entry.path, entry.is_dir(follow_symlinks=False)))
        for child, is_dir in children:
            if is_dir:
                self._delete(client, child)
            else:
                client.remove(child, **kwargs)
        client.rmdir(remote, **kwargs)

    @_smb_operation
    def download(self, path, target, progress=None, cancel=None):
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        kwargs = self._connection_kwargs()
        size = self._stat(client, remote).st_size
        done = 0
        with client.open_file(remote, mode="rb", **kwargs) as source:
            while True:
                check_cancel(cancel)
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done / size if size else 1.0)
        if done != size:
            raise IOError("SMB download ended before the expected file size")
        if progress and size == 0:
            progress(1.0)

    @_smb_operation
    def read_range(self, path, offset, length, cancel=None):
        check_cancel(cancel)
        if offset < 0 or length < 0:
            raise ValueError("SMB range offset and length must be nonnegative")
        client = self._client()
        remote = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, remote)
        with client.open_file(remote, mode="rb", **self._connection_kwargs()) as source:
            source.seek(offset)
            chunks = []
            while length:
                check_cancel(cancel)
                chunk = source.read(length)
                if not chunk:
                    raise IOError("SMB file changed during range read")
                chunks.append(chunk)
                length -= len(chunk)
        return b"".join(chunks)

    @staticmethod
    def _relative_to_share(path):
        path = ntpath.normpath(str(path))
        if not path.startswith("\\\\"):
            raise ValueError("SMB path must be a UNC path")
        parts = path[2:].split(ntpath.sep, 2)
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError("SMB path must include a server and share")
        return parts[2] if len(parts) == 3 else ""

    @staticmethod
    def _parent_in_share(path):
        relative = ntpath.normpath(path).strip(ntpath.sep)
        return relative.rpartition(ntpath.sep)[0]

    @staticmethod
    def _publish(client, temporary, destination, kwargs, *, replace_existing):
        try:
            publish = client.replace if replace_existing else client.rename
            publish(temporary, destination, **kwargs)
            return
        except OSError as exc:
            # smbclient resolves a possible DFS destination by opening it first.
            # Some servers report a missing file with a status it does not map to ENOENT.
            if getattr(exc, "ntstatus", None) != _STATUS_NO_SUCH_FILE or exc.filename != destination:
                raise
            if ntpath.dirname(temporary) != ntpath.dirname(destination):
                raise

            from smbclient._io import SMBFileTransaction, set_info
            from smbprotocol.file_info import FileRenameInformation
            from smbprotocol.open import CreateOptions, FilePipePrinterAccessMask

            temporary_share = ntpath.splitdrive(temporary)[0]
            destination_share = ntpath.splitdrive(destination)[0]
            temporary_relative = SmbDriver._relative_to_share(temporary)
            target_relative = SmbDriver._relative_to_share(destination)
            with client.open_file(temporary, mode="rb", buffering=0, desired_access=FilePipePrinterAccessMask.DELETE,
                                  create_options=CreateOptions.FILE_OPEN_REPARSE_POINT, **kwargs) as raw:
                tree = raw.fd.tree_connect
                actual_relative = ntpath.normpath(raw.fd.file_name.lstrip(ntpath.sep))
                if (tree.is_dfs_share or ntpath.normcase(tree.share_name) != ntpath.normcase(temporary_share)
                        or ntpath.normcase(temporary_share) != ntpath.normcase(destination_share)
                        or ntpath.normcase(actual_relative) != ntpath.normcase(temporary_relative)
                        or SmbDriver._parent_in_share(actual_relative)
                        != SmbDriver._parent_in_share(target_relative)):
                    raise  # Do not infer a destination across a DFS referral or parent path.
                rename = FileRenameInformation()
                # Keep the target relative to this share; ntpath treats a leaf such as
                # "a:name" as drive-qualified and would otherwise discard its parent.
                rename["file_name"] = target_relative
                rename["replace_if_exists"] = False  # Preserve a concurrent arrival.
                with SMBFileTransaction(raw) as transaction:
                    set_info(transaction, rename)

    @_smb_operation
    def upload(self, path, source, size=None, progress=None, cancel=None):
        client = self._client()
        destination = self._remote(path, allow_root=False)
        self._assert_no_reparse(client, destination, allow_missing=True)
        kwargs = self._connection_kwargs()
        replace_existing = True
        try:
            if stat.S_ISDIR(self._stat(client, destination).st_mode):
                raise IsADirectoryError(path)
        except FileNotFoundError:
            replace_existing = False
        client.makedirs(ntpath.dirname(destination), exist_ok=True, **kwargs)
        temporary = ntpath.join(ntpath.dirname(destination), transfer_temp_name())
        done = 0
        staged = False
        try:
            with client.open_file(temporary, mode="xb", **kwargs) as target:
                staged = True
                while True:
                    check_cancel(cancel)
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    target.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done / size if size else 1.0)
            if size is not None and done != int(size):
                raise IOError("source stream ended before the expected file size")
            check_cancel(cancel)
            self._publish(client, temporary, destination, kwargs, replace_existing=replace_existing)
            staged = False
            if progress and size == 0:
                progress(1.0)
        finally:
            if staged:
                try:
                    client.remove(temporary, **kwargs)
                except OSError:
                    pass
