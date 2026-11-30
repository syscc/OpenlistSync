"""Database-backed API keys; plaintext credentials are returned only at rotation."""
import hashlib
import hmac
import re
import secrets

from common import sqlBase
from common.LNG import G


def initSchema(cursor):
    for table in ('api_key', 'execution_api_key'):
        cursor.execute(f'create table if not exists {table} ('
                       'slot integer primary key check(slot=1), userId integer not null, digest text not null)')
    if 'sessionEpoch' not in {row[1] for row in cursor.execute('pragma table_info(user_list)')}:
        cursor.execute('alter table user_list add column sessionEpoch integer not null default 0')


def init():
    @sqlBase.connect_sql
    def ensure(conn):
        initSchema(conn.cursor())
        conn.commit()
    ensure()


def _table(scope):
    if scope == 'general':
        return 'api_key'
    if scope == 'execute':
        return 'execution_api_key'
    raise ValueError(G('api_key_unknown_action'))


def _digest(key):
    return hashlib.sha256(key.encode('ascii')).hexdigest()


def status(scope='general'):
    return bool(sqlBase.fetchall(f'select 1 from {_table(scope)} where slot=1'))


@sqlBase.connect_sql
def change(conn, action, userId, scope='general'):
    table = _table(scope)
    if action == 'disable':
        conn.execute(f'delete from {table} where slot=1')
        conn.commit()
        return {'enabled': False}
    if action not in ('enable', 'reset'):
        raise ValueError(G('api_key_unknown_action'))
    key = ('tx-' if scope == 'execute' else 't-') + secrets.token_hex(32)
    if action == 'enable':
        cursor = conn.execute(f'insert or ignore into {table}(slot, userId, digest) values (1, ?, ?)',
                              (userId, _digest(key)))
    else:
        cursor = conn.execute(f'update {table} set digest=?, userId=? where slot=1', (_digest(key), userId))
        if not cursor.rowcount:
            raise ValueError(G('api_key_enable_first'))
    conn.commit()
    return {'enabled': True, **({'key': key} if cursor.rowcount else {})}


def resolveUser(key, scope='general'):
    table = _table(scope)
    pattern = r't-[0-9a-f]{64}' if scope == 'general' else r'tx-[0-9a-f]{64}'
    if not isinstance(key, str) or not re.fullmatch(pattern, key):
        return None
    rows = sqlBase.fetchall_to_table(
        f'select u.id, u.userName, u.createTime, k.digest from {table} k '
        'join user_list u on k.userId=u.id where k.slot=1')
    if rows and hmac.compare_digest(rows[0]['digest'], _digest(key)):
        rows[0].pop('digest', None)
        return rows[0]
    return None
