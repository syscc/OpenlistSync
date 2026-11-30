"""Persistence helpers for TaoSync virtual storage mounts."""

import base64
import hmac
import json

from common import sqlBase
from common.config import getConfig


_SECRET_FIELDS = {
    "smb": {"password"}, "ftp": {"password"},
    "sftp": {"password", "private_key", "private_key_passphrase"},
    "aliyun": {"client_secret", "refresh_token", "refresh_proof", "access_token"},
}
_SECRET_PREFIX = "sealed:v1:"


def _cipher():
    from cryptography.fernet import Fernet
    secret = getConfig()["server"]["passwdStr"].encode("utf-8")
    key = hmac.digest(secret, b"TaoSync/storage-credentials/v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def _transform_config(driver_type, config, seal):
    result = dict(config or {})
    for field in _SECRET_FIELDS.get(driver_type, ()):
        value = result.get(field)
        if not isinstance(value, str) or not value:
            continue
        if seal and not value.startswith(_SECRET_PREFIX):
            result[field] = _SECRET_PREFIX + _cipher().encrypt(value.encode("utf-8")).decode("ascii")
        elif not seal and value.startswith(_SECRET_PREFIX):
            from cryptography.fernet import InvalidToken
            try:
                result[field] = _cipher().decrypt(value[len(_SECRET_PREFIX):].encode("ascii")).decode("utf-8")
            except (InvalidToken, UnicodeError):
                raise ValueError("cannot open saved storage credential") from None
    return result


def _storage_json(mount):
    config = _transform_config(mount["driverType"], mount["config"], True)
    return json.dumps(config, ensure_ascii=False)


def initSchema(cursor):
    """Idempotently add storage metadata without rewriting legacy engine IDs."""
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(list)").fetchall()}
    for name, definition in (("engineType", "text DEFAULT 'openlist'"), ("systemKey", "text"),
                             ("protected", "integer DEFAULT 0"), ("copyConcurrency", "integer DEFAULT 5")):
        if name not in columns:
            cursor.execute("ALTER TABLE list ADD COLUMN {} {}".format(name, definition))
    internal = cursor.execute("select id from list where systemKey in ('taosync','builtin') "
                              "or url='taosync://internal'").fetchall()
    if len(internal) > 1:
        raise ValueError('multiple system engines; cannot safely preserve job references')
    if internal:
        cursor.execute("update list set engineType='builtin', systemKey='builtin', protected=1, "
                       "url='builtin://internal', userName='OpenListSync', token=NULL where id=?", internal[0])
    else:
        cursor.execute("insert into list (remark,url,userName,token,engineType,systemKey,protected) "
                       "values ('OpenListSync','builtin://internal','OpenListSync',NULL,'builtin','builtin',1)")
    cursor.execute("update list set engineType='openlist', systemKey=NULL, protected=0 "
                   "where systemKey is not 'builtin' and (engineType is not 'openlist' "
                   "or systemKey is not NULL or protected is not 0)")
    cursor.execute("create unique index if not exists idx_list_system_key on list(systemKey)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS storage_mount(
        id integer primary key autoincrement, engineId integer not null, name text not null,
        driverType text not null, config text not null DEFAULT '{}', enabled integer DEFAULT 1,
        copyConcurrency integer DEFAULT 5, authVersion integer DEFAULT 1,
        configVersion integer DEFAULT 1, createTime integer DEFAULT (strftime('%s','now')),
        unique(engineId,name))""")
    cols = {row[1] for row in cursor.execute("PRAGMA table_info(storage_mount)").fetchall()}
    for name, definition in (("authVersion", "integer DEFAULT 1"), ("configVersion", "integer DEFAULT 1"),
                             ("copyConcurrency", "integer DEFAULT 5"), ("cacheDays", "integer not null default 30"),
                             ("cacheEpoch", "integer not null default 1")):
        if name not in cols:
            cursor.execute("ALTER TABLE storage_mount ADD COLUMN {} {}".format(name, definition))
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_storage_mount_engine_enabled ON storage_mount(engineId, enabled)")
    from common.directoryCache import SCHEMA
    cursor.execute(SCHEMA)
    cursor.execute('create index if not exists idx_cache_cloud_parent on storage_directory_cache(cloud,folderId) '
                   'where cloud is not null')


def getMountList(engineId, includeDisabled=False):
    enabled = '' if includeDisabled else ' and enabled=1'
    rows = sqlBase.fetchall_to_table(
        "select * from storage_mount where engineId=?" + enabled + " order by createTime asc, id asc",
        (engineId,),
    )
    for row in rows:
        try:
            config = json.loads(row["config"] or "{}")
        except (TypeError, ValueError):
            config = {}
        row["config"] = _transform_config(row["driverType"], config, False)
    return rows


def getMountById(mountId):
    rows = sqlBase.fetchall_to_table("select * from storage_mount where id=?", (mountId,))
    if not rows:
        raise ValueError("storage mount not found")
    row = rows[0]
    try:
        config = json.loads(row["config"] or "{}")
    except (TypeError, ValueError):
        config = {}
    row["config"] = _transform_config(row["driverType"], config, False)
    return row


def _invalidateSnapshots(conn, engineId):
    for table in ('job_source_snapshot', 'job_source_snapshot_meta'):
        conn.execute(f'delete from {table} where jobId in (select id from job where openlistId=?)', (engineId,))
    if 'deleteFingerprint' in {row[1] for row in conn.execute('pragma table_info(job_task_item)')}:
        conn.execute('update job_task_item set deleteFingerprint=null where deleteFingerprint is not null and '
                     'taskId in (select t.id from job_task t join job j on j.id=t.jobId where j.openlistId=?)', (engineId,))


@sqlBase.connect_sql
def addMount(conn, mount, target=None):
    conn.execute('begin immediate')
    query = (
        "insert into storage_mount (engineId, name, driverType, config, enabled, copyConcurrency, cacheDays) "
        "select :engineId, :name, :driverType, :config, :enabled, :copyConcurrency, :cacheDays"
    )
    values = {**mount, "config": _storage_json(mount),
              "enabled": mount.get("enabled", 1), "copyConcurrency": mount.get("copyConcurrency", 5),
              "cacheDays": mount.get('cacheDays', 30)}
    if mount['driverType'] == 'crypt':
        if not target or target['id'] != mount['config']['target_mount_id']:
            raise ValueError('crypt mount requires a validated target')
        query += (" from storage_mount where id=:target and engineId=:engineId "
                  "and enabled=1 and driverType!='crypt' and configVersion=:version")
        values.update(target=target['id'], version=target['configVersion'])
    cursor = conn.execute(query, values)
    if cursor.rowcount != 1:
        raise ValueError("target mount changed; reload and retry")
    _invalidateSnapshots(conn, mount['engineId'])
    conn.commit()
    return cursor.lastrowid


def _isReferenced(conn, mountId):
    # Disabled crypt mounts still own their reference and may be enabled again.
    return conn.execute("select 1 from storage_mount where driverType='crypt' and "
                        "json_extract(config, '$.target_mount_id')=? limit 1", (mountId,)).fetchone() is not None


@sqlBase.connect_sql
def updateMount(conn, mount):
    conn.execute("begin immediate")
    if mount["changesBackingLocation"] and _isReferenced(conn, mount["id"]):
        raise ValueError("cannot disable or relocate a mount referenced by a crypt mount")
    cursor = conn.execute(
        "update storage_mount set name=:name, driverType=:driverType, config=:config, enabled=:enabled, "
        "configVersion=configVersion + 1, authVersion=:authVersion, copyConcurrency=:copyConcurrency, "
        "cacheDays=:cacheDays, cacheEpoch=cacheEpoch+:resetCache "
        "where id=:id and configVersion=:expectedVersion and copyConcurrency=:expectedConcurrency",
        {
            **mount,
            "config": _storage_json(mount),
            "enabled": mount.get("enabled", 1),
            "copyConcurrency": mount.get("copyConcurrency", 5),
            "cacheDays": mount.get('cacheDays', 30), "resetCache": int(mount.get('resetCache', True)),
        },
    )
    if cursor.rowcount != 1:
        raise ValueError("storage configuration changed; reload and retry")
    if mount.get('resetCache', True):
        conn.execute('delete from storage_directory_cache where mountId=?', (mount['id'],))
    if mount.get('changesIdentity', True):
        _invalidateSnapshots(conn, mount['engineId'])
    conn.commit()


@sqlBase.connect_sql
def updateMountTokens(conn, mountId, expectedAuthVersion, tokenValues, expectedTokens=None):
    """Merge rotated cloud tokens only if the originating config is current."""
    conn.execute("begin immediate")
    row = conn.execute("select config from storage_mount where id=? and driverType='aliyun' and authVersion=?",
                       (mountId, expectedAuthVersion)).fetchone()
    if row is None:
        return None
    config = _transform_config("aliyun", json.loads(row[0]), False)
    if expectedTokens and any(config.get(key) != value for key, value in expectedTokens.items()):
        return {"conflict": True, "config": config}
    driveId = config.get("drive_id")
    if driveId and tokenValues.get("drive_id", driveId) != driveId:
        return {"conflict": True, "config": config}
    config.update(tokenValues)
    conn.execute("update storage_mount set config=?, configVersion=configVersion + 1 where id=?",
                 (json.dumps(_transform_config("aliyun", config, True), ensure_ascii=False), mountId))
    conn.commit()
    return True


def updateCopyConcurrency(mountId, value):
    sqlBase.execute_update("update storage_mount set copyConcurrency=? where id=?", (value, mountId))


@sqlBase.connect_sql
def updateCachePolicy(conn, mountId, concurrency, days):
    # Only policy fields are changed; concurrent credential rotations remain intact.
    with conn:
        if conn.execute('update storage_mount set copyConcurrency=?, cacheDays=?, configVersion=configVersion+1, '
                        'cacheEpoch=cacheEpoch+((cacheDays=0)!=(?=0)) where id=?',
                        (concurrency, days, days, mountId)).rowcount != 1:
            raise ValueError('storage mount not found')
        if days == 0:
            conn.execute('delete from storage_directory_cache where mountId=?', (mountId,))
        return conn.execute('select cacheEpoch from storage_mount where id=?', (mountId,)).fetchone()[0]


@sqlBase.connect_sql
def removeMount(conn, mountId, engineId):
    conn.execute("begin immediate")
    if _isReferenced(conn, mountId):
        raise ValueError("remove the referencing crypt mount first")
    if conn.execute("delete from storage_mount where id=? and engineId=?", (mountId, engineId)).rowcount != 1:
        raise ValueError('storage mount not found')
    conn.execute('delete from storage_directory_cache where mountId=?', (mountId,))
    _invalidateSnapshots(conn, engineId)
    conn.commit()
