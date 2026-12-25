import logging
import sqlite3
import threading
from collections.abc import Mapping
from functools import wraps

from common.LNG import G
from common.config import getConfig

DB_LOCK = threading.RLock()


def connect_sql(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        with DB_LOCK:
            cfg = getConfig()
            conn = sqlite3.connect(cfg['db']['dbname'])
            try:
                return func(conn, *args, **kwargs)
            finally:
                conn.close()

    return wrapper


@connect_sql
def fetchall(conn, query, params=()):
    cursor = conn.cursor()
    cursor.execute(query, params)
    rst = cursor.fetchall()
    cursor.close()
    return rst


@connect_sql
def fetch_first_val(conn, query, params=()):
    cursor = conn.cursor()
    cursor.execute(query, params)
    rst = cursor.fetchone()
    cursor.close()
    return rst[0]


@connect_sql
def fetchall_to_table(conn, query, params=()):
    cursor = conn.cursor()
    cursor.execute(query, params)
    rst = cursor.fetchall()
    columns = [column[0] for column in cursor.description]
    cursor.close()
    results = []
    for row in rst:
        results.append(dict(zip(columns, row)))
    return results


def fetchall_to_page(sql, params=None):
    if params is None:
        params = {}
    elif not isinstance(params, Mapping):
        return fetchall_to_table(sql, params)
    params = dict(params)
    pageSize = params.get('pageSize')
    pageNum = params.get('pageNum')
    if pageNum is None or pageSize is None:
        return fetchall_to_table(sql, params)
    pageSize = max(1, int(pageSize))
    pageNum = max(1, int(pageNum))
    query_params = {key: value for key, value in params.items()
                    if key not in ('pageSize', 'pageNum', 'offset')}
    page_params = dict(query_params, pageSize=pageSize, offset=(pageNum - 1) * pageSize)
    rst = fetchall_to_table(sql.rstrip(';') + ' limit :pageSize offset :offset', page_params)
    count_sql = 'select count(*) from (' + sql.rstrip(';') + ') as _page_count'
    count = fetch_first_val(count_sql, query_params)
    return {
        'list': rst,
        'count': count
    }


@connect_sql
def execute_insert(conn, query, params=()):
    cursor = conn.cursor()
    try:
        cursor.execute(query, params)
        lastId = cursor.lastrowid
        conn.commit()
    except sqlite3.IntegrityError as e:
        logger = logging.getLogger()
        logger.exception(e)
        raise Exception(G('same_exists'))
    except Exception as e:
        raise Exception(e)
    finally:
        cursor.close()
    return lastId


@connect_sql
def execute_manny(conn, query, params=()):
    cursor = conn.cursor()
    cursor.executemany(query, params)
    conn.commit()
    cursor.close()


@connect_sql
def execute_update(conn, query, params=()):
    cursor = conn.cursor()
    cursor.execute(query, params)
    conn.commit()
    cursor.close()


def check_and_add_sql(sql, params, data):
    """
    检查字段并自动生成sql
    :param sql: 初始sql
    :param params: 参数列表，例如['sort','remark']
    :param data: 入参对象
    :return 生成的sql
    """
    flag = 0
    for item in params:
        if item in data:
            sql += " {}=:{},".format(item, item)
            flag += 1
    if flag == 0 or 'id' not in data:
        raise Exception(G('lost_part'))
    sql = sql[:-1]
    sql += " where id=:id"
    return sql
