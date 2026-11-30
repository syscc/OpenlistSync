import base64
import binascii
import hashlib
import json
import ntpath
import os
import posixpath
import unicodedata
from urllib.parse import urlsplit

from service.storage.drivers.base import normalize_path
from service.storage.localAccess import mounted_trees_overlap


def virtual_paths_overlap(first_path, second_path, case_sensitive=True):
    first = normalize_path(first_path)
    second = normalize_path(second_path)
    if not case_sensitive:
        first = first.casefold()
        second = second.casefold()
    return _path_overlaps(first, second)


def _mount_lookup(mounts):
    rows = mounts.values() if isinstance(mounts, dict) else mounts
    return {str(row["name"]): row for row in rows}


def _resolve_mount(mounts, path):
    normalized = normalize_path(path, allow_root=False)
    parts = normalized.strip("/").split("/")
    mount = mounts.get(parts[0])
    if mount is None:
        return None, None
    relative = "/" + "/".join(parts[1:]) if len(parts) > 1 else "/"
    return mount, relative


def _path_overlaps(first, second, separator="/"):
    first = first.rstrip(separator) or separator
    second = second.rstrip(separator) or separator
    return (
        first == second
        or first.startswith(second.rstrip(separator) + separator)
        or second.startswith(first.rstrip(separator) + separator)
    )


def _local_path(config, relative):
    root = config.get("root_path") or config.get("path")
    if not root:
        return None
    root = os.path.realpath(os.path.abspath(os.path.expanduser(str(root))))
    parts = normalize_path(relative).strip("/").split("/") if relative != "/" else []
    return os.path.normcase(os.path.realpath(os.path.join(root, *parts)))


def _local_lineage(path):
    # Compare objects, not host-OS spelling rules: mounted volumes may normalize differently.
    ancestors = []
    missing = []
    while True:
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            missing.append(os.path.basename(path))
        else:
            if not info.st_ino:
                raise OSError("local filesystem does not expose stable object identities")
            ancestors.append((info.st_dev, info.st_ino))
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return ancestors, tuple(unicodedata.normalize("NFC", p.casefold()) for p in reversed(missing))


def _local_paths_overlap(first_config, first_relative, second_config, second_relative):
    first = _local_path(first_config, first_relative)
    second = _local_path(second_config, second_relative)
    if first is None or second is None:
        return True
    try:
        a, tail_a = _local_lineage(first)
        b, tail_b = _local_lineage(second)
        if not a or not b or (not tail_a and a[0] in b) or (not tail_b and b[0] in a):
            return True
        if tail_a and tail_b and a[0] == b[0]:
            if tail_a[:len(tail_b)] == tail_b or tail_b[:len(tail_a)] == tail_a:
                return True
        return mounted_trees_overlap(first, second)
    except (OSError, ValueError):
        return True  # An unreadable ancestor or mount table is not proof of separation.


def _host(value):
    return str(value or "").strip().rstrip(".").casefold()


def _smb_descriptor(config, relative):
    server = _host(config.get("host") or config.get("server"))
    share = str(config.get("share") or "").strip().strip("\\/").casefold()
    try:
        port = int(config.get("port") or 445)
    except (TypeError, ValueError):
        return None
    if not server or not share:
        return None
    root = str(config.get("root_path") or "").replace("/", "\\").strip("\\")
    child = normalize_path(relative).strip("/").replace("/", "\\")
    path = ntpath.normpath(ntpath.join("\\", root, child)).casefold()
    return ("smb", server, port, share), path


def _remote_descriptor(driver_type, config, relative):
    default_port = 21 if driver_type == "ftp" else 22
    try:
        port = int(config.get("port") or default_port)
    except (TypeError, ValueError):
        return None
    host = _host(config.get("host"))
    if driver_type == "ftp":
        username = str(config.get("username") or "anonymous")
    else:
        username = str(config.get("username") or "").strip()
    if not host or not username:
        return None
    root = str(config.get("root_path") or "/").replace("\\", "/")
    root = "/" + root.strip("/") if root.strip("/") else "/"
    path = posixpath.normpath(posixpath.join(root, normalize_path(relative).lstrip("/")))
    return (driver_type, host, port, username), path


def _api_identity(value):
    value = str(value or "https://openapi.alipan.com").strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        if not parsed.netloc:
            return ("raw", value.casefold())
        scheme = (parsed.scheme or "https").casefold()
        host = (parsed.hostname or "").casefold()
        port = parsed.port
    except ValueError:
        return None
    if port == (80 if scheme == "http" else 443):
        port = None
    path = posixpath.normpath(parsed.path or "/").rstrip("/") or "/"
    return (scheme, host, port, path, parsed.username, parsed.password, parsed.query, parsed.fragment)


def _jwt_subject(token):
    try:
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        value = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        subject = value.get("sub")
        return str(subject) if subject is not None else None
    except (IndexError, ValueError, TypeError, KeyError, json.JSONDecodeError,
            binascii.Error, UnicodeDecodeError):
        return None


def _aliyun_account(config):
    client_id = str(config.get("client_id") or "").strip()
    refresh_token = str(config.get("refresh_token") or "").strip()
    subject = _jwt_subject(refresh_token)
    if client_id and subject:
        return "subject", client_id, subject
    if client_id and refresh_token:
        digest = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
        return "token", client_id, digest
    return None


def _aliyun_same_backend(first, second):
    first_api = _api_identity(first.get("api_url"))
    second_api = _api_identity(second.get("api_url"))
    if first_api is None or second_api is None or first_api != second_api:
        return None
    first_drive = str(first.get("drive_id") or "").strip()
    second_drive = str(second.get("drive_id") or "").strip()
    if first_drive and second_drive:
        return first_drive == second_drive
    first_account = _aliyun_account(first)
    second_account = _aliyun_account(second)
    if (first_account is not None and first_account == second_account
            and (first.get("drive_type") or "resource") == (second.get("drive_type") or "resource")):
        return True
    return None


def _aliyun_paths_overlap(first_config, first_relative, second_config, second_relative):
    same_drive = _aliyun_same_backend(first_config, second_config)
    if same_drive is not True:
        return same_drive
    first_root = str(first_config.get("root_folder_id") or "root")
    second_root = str(second_config.get("root_folder_id") or "root")
    if first_root != second_root:
        return True
    return _path_overlaps(normalize_path(first_relative), normalize_path(second_relative))


def alias_path(source, path, other):
    """Map a known alias for cache repair only; never used as evidence for unlink."""
    if source.get('id') is not None and source['id'] == other['id']:
        return path
    kind = source['driverType']
    if kind != other['driverType']:
        return None
    a, b = source['config'], other['config']
    if kind == 'aliyun':
        same = _aliyun_same_backend(a, b)
        if same is not True:
            return '/' if same is None else None
        return path if (a.get('root_folder_id') or 'root') == (b.get('root_folder_id') or 'root') else '/'
    if kind == 'local':
        item, base = _local_path(a, path), _local_path(b, '/')
        if item and base and item.startswith(base.rstrip(os.sep) + os.sep):
            return '/' + os.path.relpath(item, base).replace(os.sep, '/')
        # Bind mounts and case-folding volumes do not necessarily share a lexical prefix.
        return '/' if _local_paths_overlap(a, path, b, '/') else None
    if kind in ('smb', 'sftp', 'ftp'):
        descriptor = _smb_descriptor if kind == 'smb' else lambda cfg, rel: _remote_descriptor(kind, cfg, rel)
        left, right = descriptor(a, '/'), descriptor(b, '/')
        if left and left == right:
            return path
        if _driver_path_relation(source, path, other, '/', protect_alias=True) is True:
            return '/'
    return None


def _backing_scope(mount, relative, by_id):
    if mount["driverType"] != "crypt":
        return mount, relative
    config = mount.get("config") or {}
    return by_id.get(config.get("target_mount_id")), normalize_path(config.get("target_path") or "/")


def _driver_path_relation(first_mount, first_relative, second_mount, second_relative, *, protect_alias=False):
    first_type = str(first_mount.get("driverType") or "").strip().lower()
    second_type = str(second_mount.get("driverType") or "").strip().lower()
    if first_type != second_type:
        return None
    first_config = first_mount.get("config") or {}
    second_config = second_mount.get("config") or {}
    if first_type == "local":
        return _local_paths_overlap(first_config, first_relative, second_config, second_relative)
    if first_type == "smb":
        first = _smb_descriptor(first_config, first_relative)
        second = _smb_descriptor(second_config, second_relative)
        separator = ntpath.sep
    elif first_type in ("ftp", "sftp"):
        first = _remote_descriptor(first_type, first_config, first_relative)
        second = _remote_descriptor(second_type, second_config, second_relative)
        separator = "/"
    elif first_type == "aliyun":
        if first_mount is second_mount:
            return _path_overlaps(first_relative, second_relative)
        return _aliyun_paths_overlap(first_config, first_relative, second_config, second_relative)
    else:
        return None
    if first is None or second is None or first[0] != second[0]:
        return None
    if _path_overlaps(first[1], second[1], separator):
        return True
    if first_type == "smb" and any(first_config.get(k, "") != second_config.get(k, "")
                                   for k in ("domain", "username")):
        return None
    folded = [unicodedata.normalize("NFC", path.casefold()) for path in (first[1], second[1])]
    if _path_overlaps(*folded, separator=separator):
        return True if protect_alias else None
    return False


def _same_vault_relation(mount, backing, root, first, second, first_dir, second_dir):
    if _path_overlaps(first, second):
        return True
    map_path = getattr(mount.get("driver"), "identity_path", None)
    if map_path is not None:
        first = map_path(first, directory=first_dir)
        second = map_path(second, directory=second_dir)
    else:
        # Configuration-only callers have no cipher. Clear directory names are
        # usable; an opaque file is contained somewhere in its logical parent.
        if (mount.get("config") or {}).get("encrypt_dir_names", False):
            return None
        if not first_dir and not second_dir and posixpath.dirname(first) == posixpath.dirname(second):
            return False  # Different leaf names encrypt to different components in this directory.
        first = posixpath.join(root, (first if first_dir else posixpath.dirname(first)).lstrip("/"))
        second = posixpath.join(root, (second if second_dir else posixpath.dirname(second)).lstrip("/"))
    return _driver_path_relation(backing, first, backing, second, protect_alias=True)


def mount_path_relation(mounts, first_path, second_path):
    """True: overlapping or protected; False: proven disjoint; None: unknown."""
    lookup = _mount_lookup(mounts)
    first_mount, first_relative = _resolve_mount(lookup, first_path)
    second_mount, second_relative = _resolve_mount(lookup, second_path)
    if first_mount is None or second_mount is None:
        return None
    first_crypt = first_mount.get("driverType") == "crypt"
    second_crypt = second_mount.get("driverType") == "crypt"
    if not first_crypt and not second_crypt:
        return _driver_path_relation(first_mount, first_relative, second_mount, second_relative)

    by_id = {row["id"]: row for row in lookup.values()}
    first_backing, first_scope = _backing_scope(first_mount, first_relative, by_id)
    second_backing, second_scope = _backing_scope(second_mount, second_relative, by_id)
    if first_backing is None or second_backing is None:
        return True  # A broken vault cannot be a safe source or destination.
    if first_mount is second_mount:
        return _same_vault_relation(first_mount, first_backing, first_scope, first_relative, second_relative,
                                    first_path.endswith("/") or first_relative == "/",
                                    second_path.endswith("/") or second_relative == "/")
    # A raw view of any part of this vault could overwrite or clean its data or name records.
    return _driver_path_relation(first_backing, first_scope, second_backing, second_scope, protect_alias=True)


def mount_paths_overlap(mounts, first_path, second_path):
    """Compatibility predicate for copy planning and cache invalidation, not proof for unlink."""
    return mount_path_relation(mounts, first_path, second_path) is True
