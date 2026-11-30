"""Android persistent private data-root resolution and atomic legacy migration."""
import os
import hmac
import shutil
import stat
import tempfile

SHELL_TOKEN_FILENAME = '.shell_token'
_MIGRATION_MARKER = '.android_data_migrated'
_PERSISTENT_MARKER_FILES = ('openlistsync.db', 'secret.key', 'config.ini', _MIGRATION_MARKER)
_REQUIRED_CORE_FILES = ('openlistsync.db', 'secret.key')
_SQLITE_SIDECAR_FILES = ('openlistsync.db-journal', 'openlistsync.db-wal', 'openlistsync.db-shm')


def shell_proof(key, role, nonce):
    return hmac.digest(key.encode('ascii'), (role + ':' + nonce).encode('ascii'), 'sha256').hex()


def _is_same_or_inside(path, ancestor):
    real_path, real_ancestor = os.path.realpath(path), os.path.realpath(ancestor)
    try:
        return os.path.commonpath([real_path, real_ancestor]) == real_ancestor
    except ValueError:
        return False


def _check_path(path, allow_missing=True):
    """Reject symlinks in all existing components; return False on missing path."""
    path = os.path.abspath(path)
    current = os.path.abspath(os.sep)
    for part in path.split(os.sep)[1:]:
        if not part:
            continue
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if allow_missing:
                return False
            raise
        if stat.S_ISLNK(mode):
            raise OSError('Android private path contains a symbolic link')
    return True


def _validate_tree(path):
    mode = os.lstat(path).st_mode
    if not stat.S_ISDIR(mode):
        raise OSError('Android private data entry is not a directory')
    for name in os.listdir(path):
        entry = os.path.join(path, name)
        mode = os.lstat(entry).st_mode
        if name == SHELL_TOKEN_FILENAME:
            if not stat.S_ISREG(mode):
                raise OSError('Android shell-token entry is not a regular file')
            continue
        if stat.S_ISDIR(mode):
            _validate_tree(entry)
        elif not stat.S_ISREG(mode):
            raise OSError('Android private data contains an unsupported entry')


def _validate_persistent_core(data_dir):
    """Validate the persistent database/key pair without repairing mismatches."""
    for name in (*_REQUIRED_CORE_FILES, *_SQLITE_SIDECAR_FILES):
        path = os.path.join(data_dir, name)
        if not os.path.lexists(path):
            continue
        mode = os.lstat(path).st_mode
        if not stat.S_ISREG(mode):
            raise OSError(f'Android persistent core entry is not a regular file: {name}')
    db_path = os.path.join(data_dir, 'openlistsync.db')
    if not os.path.exists(db_path) and any(os.path.exists(os.path.join(data_dir, name)) for name in _SQLITE_SIDECAR_FILES):
        raise OSError('Android database sidecars lack their main database; restore the complete backup')
    if os.path.exists(db_path) and os.path.getsize(db_path) > 0:
        key_path = os.path.join(data_dir, 'secret.key')
        if not os.path.exists(key_path) or os.path.getsize(key_path) == 0:
            raise OSError('Android persistent database has no matching non-empty key')


def resolve_android_data_root(app_dir, env=None):
    env_map = os.environ if env is None else env
    app_path = os.path.abspath(app_dir)
    private = (env_map.get('ANDROID_PRIVATE') or '').strip()
    if private:
        candidate = os.path.abspath(private)
        if not _is_same_or_inside(candidate, app_path):
            return candidate
    if os.path.basename(app_path) == 'app':
        return os.path.dirname(app_path)
    return app_path


def _copy_data_tree(source, staging):
    for name in os.listdir(source):
        if name == SHELL_TOKEN_FILENAME:
            continue
        src = os.path.join(source, name)
        dst = os.path.join(staging, name)
        mode = os.lstat(src).st_mode
        if stat.S_ISDIR(mode):
            os.mkdir(dst, stat.S_IMODE(mode))
            _copy_data_tree(src, dst)
        elif stat.S_ISREG(mode):
            with open(src, 'rb') as inp, open(dst, 'xb') as out:
                shutil.copyfileobj(inp, out)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(dst, stat.S_IMODE(mode))
        else:
            raise OSError('Android private data contains an unsupported entry')


def migrate_legacy_android_data(app_dir, data_root):
    """Atomically publish complete legacy data. On failure retain all old data."""
    app_path, root_path = os.path.abspath(app_dir), os.path.abspath(data_root)
    legacy, target = os.path.join(app_path, 'data'), os.path.join(root_path, 'data')
    if os.path.realpath(legacy) == os.path.realpath(target) or not os.path.lexists(legacy):
        return False
    _check_path(root_path)
    _check_path(legacy, allow_missing=False)
    if not os.path.isdir(legacy):
        raise OSError('Legacy Android data path is not a directory')
    _validate_tree(legacy)
    if os.path.lexists(target):
        _check_path(target, allow_missing=False)
        if not os.path.isdir(target):
            raise OSError('Android private data target is not a directory')
        _validate_tree(target)
        _validate_persistent_core(target)
        present_markers = [name for name in _PERSISTENT_MARKER_FILES
                           if os.path.lexists(os.path.join(target, name))]
        if present_markers:
            if not os.path.exists(os.path.join(target, 'openlistsync.db')):
                if os.path.exists(os.path.join(legacy, 'openlistsync.db')):
                    raise OSError('Android private data target has incomplete core files')
                return False
            if not all(os.path.isfile(os.path.join(target, name)) and
                       os.path.getsize(os.path.join(target, name)) > 0
                       for name in _REQUIRED_CORE_FILES):
                raise OSError('Android private data target has incomplete core files')
            return False
        raise OSError('Android private data target conflicts with legacy data')
    entries = [name for name in os.listdir(legacy) if name != SHELL_TOKEN_FILENAME]
    if not entries:
        return False
    _validate_persistent_core(legacy)
    staging = tempfile.mkdtemp(prefix='.android-data-', dir=root_path)
    try:
        _copy_data_tree(legacy, staging)
        with open(os.path.join(staging, _MIGRATION_MARKER), 'xb') as marker:
            marker.write(b'1')
            marker.flush()
            os.fsync(marker.fileno())
        _validate_tree(staging)
        _validate_persistent_core(staging)
        # Same filesystem: one directory rename publishes the complete data set.
        os.rename(staging, target)
        staging = None
    finally:
        if staging and os.path.exists(staging):
            shutil.rmtree(staging)
    # Keep the complete source intact until the private root has been published;
    # p4a may remove it later when replacing files/app.
    return True


def prepare_android_data_root(app_dir, env=None):
    root = resolve_android_data_root(app_dir, env=env)
    _check_path(root)
    os.makedirs(root, exist_ok=True)
    _check_path(root, allow_missing=False)
    migrate_legacy_android_data(app_dir, root)
    data = os.path.join(root, 'data')
    if os.path.lexists(data):
        _check_path(data, allow_missing=False)
        if not os.path.isdir(data):
            raise OSError('Android private data path is not a directory')
    else:
        os.mkdir(data, 0o700)
    _validate_persistent_core(data)
    log_dir = os.path.join(data, 'log')
    if os.path.lexists(log_dir):
        _check_path(log_dir, allow_missing=False)
        if not os.path.isdir(log_dir):
            raise OSError('Android private log path is not a directory')
    else:
        os.mkdir(log_dir, 0o700)
    return root
