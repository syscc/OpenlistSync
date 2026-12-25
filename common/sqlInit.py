from common import commonUtils
from common import sqlBase
from common.config import DEFAULT_PASSWORD, getConfig
from mapper import jobLinkMapper, storageMapper
from service.system.apiKey import initSchema as initApiKeySchema

SCHEMA_VERSION = 260735


def _add_column_if_missing(cursor, table, column, definition):
    columns = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        cursor.execute(f"alter table {table} add column {column} {definition}")


def _table_exists(cursor, table):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
    return cursor.fetchone() is not None


def _rename_legacy_column(cursor, table, current, legacy, definition):
    columns = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
    if current not in columns and legacy in columns:
        cursor.execute(f"alter table {table} rename column {legacy} to {current}")
    elif current not in columns:
        cursor.execute(f"alter table {table} add column {current} {definition}")
    elif legacy in columns:
        cursor.execute(f"update {table} set {current}={legacy} where {current} is null")


def _ensure_source_snapshot_tables(cursor):
    if _table_exists(cursor, 'job'):
        _add_column_if_missing(cursor, 'job', 'sourceMode', 'integer DEFAULT 0')
    cursor.execute("create table if not exists job_source_snapshot_meta("
                   "jobId integer primary key, initialized integer DEFAULT 0, "
                   "scanTime integer DEFAULT NULL, entryCount integer DEFAULT 0, "
                   "fullScanTime integer DEFAULT NULL, identity text DEFAULT NULL)"
                   )
    _add_column_if_missing(cursor, 'job_source_snapshot_meta', 'initialized', 'integer DEFAULT 0')
    _add_column_if_missing(cursor, 'job_source_snapshot_meta', 'scanTime', 'integer DEFAULT NULL')
    _add_column_if_missing(cursor, 'job_source_snapshot_meta', 'entryCount', 'integer DEFAULT 0')
    _add_column_if_missing(cursor, 'job_source_snapshot_meta', 'fullScanTime', 'integer DEFAULT NULL')
    _add_column_if_missing(cursor, 'job_source_snapshot_meta', 'identity', 'text DEFAULT NULL')
    cursor.execute("create table if not exists job_source_snapshot("
                   "jobId integer not null, path text not null, isDir integer DEFAULT 0, "
                   "size integer DEFAULT NULL, fingerprint text DEFAULT NULL, "
                   "primary key (jobId, path))"
                   )
    _add_column_if_missing(cursor, 'job_source_snapshot', 'isDir', 'integer DEFAULT 0')
    _add_column_if_missing(cursor, 'job_source_snapshot', 'size', 'integer DEFAULT NULL')
    _add_column_if_missing(cursor, 'job_source_snapshot', 'fingerprint', 'text DEFAULT NULL')


def _ensure_media_tables(cursor):
    cursor.execute("create table if not exists media_scraping_job("
                   "id integer primary key autoincrement, groupKey text unique, taskName text, path text, "
                   "openlistId integer, openlistName text, request text, latestTaskId integer, "
                   "status integer DEFAULT 1, total integer DEFAULT 0, changed integer DEFAULT 0, "
                   "successNum integer DEFAULT 0, failNum integer DEFAULT 0, skipNum integer DEFAULT 0, "
                   "elapsed real, updateTime integer, createTime integer DEFAULT (strftime('%s', 'now')))"
                   )
    cursor.execute("create table if not exists media_scraping_task("
                   "id integer primary key autoincrement, jobId integer, taskName text, path text, "
                   "openlistId integer, openlistName text, status integer DEFAULT 1, apply integer DEFAULT 1, "
                   "usedPreviewPlans integer DEFAULT 0, total integer DEFAULT 0, changed integer DEFAULT 0, "
                   "successNum integer DEFAULT 0, failNum integer DEFAULT 0, skipNum integer DEFAULT 0, "
                   "elapsed real, rootRenames text, stdout text, stderr text, errMsg text, request text, "
                   "updateTime integer, createTime integer DEFAULT (strftime('%s', 'now')))"
                   )
    cursor.execute("create table if not exists media_scraping_task_item("
                   "id integer primary key autoincrement, taskId integer, srcPath text, targetPath text, "
                   "status integer DEFAULT 0, title text, year text, season text, episode text, errMsg text, "
                   "createTime integer DEFAULT (strftime('%s', 'now')))"
                   )

    expected_columns = {
        'media_scraping_job': {
            'groupKey': 'text', 'taskName': 'text', 'path': 'text', 'openlistId': 'integer',
            'openlistName': 'text', 'request': 'text', 'latestTaskId': 'integer',
            'status': 'integer DEFAULT 1', 'total': 'integer DEFAULT 0', 'changed': 'integer DEFAULT 0',
            'successNum': 'integer DEFAULT 0', 'failNum': 'integer DEFAULT 0', 'skipNum': 'integer DEFAULT 0',
            'elapsed': 'real', 'updateTime': 'integer', 'createTime': 'integer',
        },
        'media_scraping_task': {
            'jobId': 'integer', 'taskName': 'text', 'path': 'text', 'openlistId': 'integer',
            'openlistName': 'text', 'status': 'integer DEFAULT 1', 'apply': 'integer DEFAULT 1',
            'usedPreviewPlans': 'integer DEFAULT 0', 'total': 'integer DEFAULT 0',
            'changed': 'integer DEFAULT 0', 'successNum': 'integer DEFAULT 0',
            'failNum': 'integer DEFAULT 0', 'skipNum': 'integer DEFAULT 0', 'elapsed': 'real',
            'rootRenames': 'text', 'stdout': 'text', 'stderr': 'text', 'errMsg': 'text',
            'request': 'text', 'updateTime': 'integer', 'createTime': 'integer',
        },
        'media_scraping_task_item': {
            'taskId': 'integer', 'srcPath': 'text', 'targetPath': 'text', 'status': 'integer DEFAULT 0',
            'title': 'text', 'year': 'text', 'season': 'text', 'episode': 'text', 'errMsg': 'text',
            'createTime': 'integer',
        },
    }
    for table, columns in expected_columns.items():
        for column, definition in columns.items():
            _add_column_if_missing(cursor, table, column, definition)


def _ensure_notify_table(cursor):
    cursor.execute("create table if not exists notify("
                   "id integer primary key autoincrement, enable integer DEFAULT 1, method integer, "
                   "params text, createTime integer DEFAULT (strftime('%s', 'now')), "
                   "onlyFailed integer not null default 0, remark text)")
    _add_column_if_missing(cursor, 'notify', 'onlyFailed', 'integer not null default 0')
    _add_column_if_missing(cursor, 'notify', 'remark', 'text')


def _ensure_history_indexes(cursor):
    if {'taskId', 'status'} <= {row[1] for row in cursor.execute('pragma table_info(job_task_item)')}:
        cursor.execute('create index if not exists idx_job_item_task on job_task_item(taskId, status)')
    if {'jobId', 'createTime', 'id'} <= {row[1] for row in cursor.execute('pragma table_info(job_task)')}:
        cursor.execute('create index if not exists idx_job_latest on job_task(jobId, createTime desc, id desc)')


def _reconcile_current_schema(cursor):
    if not _table_exists(cursor, 'list'):
        for legacy_table in ('openlist_list', 'alist_list'):
            if _table_exists(cursor, legacy_table):
                cursor.execute(f"alter table {legacy_table} rename to list")
                break
        else:
            cursor.execute("create table list("
                           "id integer primary key autoincrement, remark text, url text, userName text, "
                           "token text, createTime integer DEFAULT (strftime('%s', 'now')), "
                           "unique (url, userName))")

    if _table_exists(cursor, 'job'):
        _rename_legacy_column(cursor, 'job', 'openlistId', 'alistId', 'integer')
        _add_column_if_missing(cursor, 'job', 'minFileSize', 'integer DEFAULT NULL')
        _add_column_if_missing(cursor, 'job', 'maxFileSize', 'integer DEFAULT NULL')
    if _table_exists(cursor, 'job_task_item'):
        _rename_legacy_column(cursor, 'job_task_item', 'openlistTaskId', 'alistTaskId', 'text')
        _add_column_if_missing(cursor, 'job_task_item', 'rapidUpload', 'integer not null default 0')
        for name, kind in (('originalItemId', 'integer'), ('retryTaskId', 'integer'), ('retryStatus', 'integer'),
                           ('retryProgress', 'real'), ('retryErrMsg', 'text'), ('deleteFingerprint', 'text')):
            _add_column_if_missing(cursor, 'job_task_item', name, kind)
    _ensure_history_indexes(cursor)

    cursor.execute("create table if not exists system_config("
                   "key text primary key, value text, "
                   "updateTime integer DEFAULT (strftime('%s', 'now')))"
                   )
    _add_column_if_missing(cursor, 'system_config', 'updateTime', 'integer')
    _ensure_source_snapshot_tables(cursor)
    _ensure_media_tables(cursor)
    _ensure_notify_table(cursor)
    initApiKeySchema(cursor)
    jobLinkMapper.initSchema(cursor)
    storageMapper.initSchema(cursor)


@sqlBase.connect_sql
def init_sql(conn):
    cuVersion = SCHEMA_VERSION
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    cursor = conn.cursor()
    # sqlite3 does not implicitly start a transaction for DDL.
    cursor.execute('begin immediate')
    cursor.execute("SELECT name FROM sqlite_master WHERE name='user_list'")
    passwd = None
    if cursor.fetchone() is None:
        configured_password = getConfig()['server']['password']
        passwd = (commonUtils.generatePasswd()
                  if configured_password == DEFAULT_PASSWORD
                  else configured_password)
        cursor.execute("create table user_list("
                       "id integer primary key autoincrement,"
                       "userName text,"                             # 用户名
                       "passwd text,"                               # 密码
                       f"sqlVersion integer DEFAULT {cuVersion},"   # 数据库版本
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        cursor.execute("insert into user_list(userName, passwd) values ('admin', ?)",
                       (commonUtils.hashPasswd(passwd), ))
        cursor.execute("create table list("
                       "id integer primary key autoincrement,"
                       "remark text,"       # 备注
                       "url text,"          # 地址，例如http://localhost:5244
                       "userName text,"     # 用户名
                       "token text,"        # 令牌
                       "createTime integer DEFAULT (strftime('%s', 'now')),"
                       " unique (url, userName))")
        cursor.execute("create table job("
                       "id integer primary key autoincrement,"
                       "enable integer DEFAULT 1,"          # 启用，1-启用，0-停用
                       "remark text,"                       # 备注
                       "srcPath text,"                      # 来源目录，结尾有无斜杠都可，建议有斜杠
                       "dstPath text,"                      # 目标目录，结尾有无斜杠都可，建议有斜杠，多个以英文冒号[:]分隔
                       "openlistId integer,"                # 引擎id，list.id
                       "useCacheT integer DEFAULT 0,"       # 扫描目标目录时，是否使用缓存，0-不使用，1-使用
                       "scanIntervalT integer DEFAULT 0,"   # 目标目录扫描间隔，单位秒
                       "useCacheS integer DEFAULT 0,"       # 扫描源目录时，是否使用缓存，0-不使用，1-使用
                       "scanIntervalS integer DEFAULT 0,"   # 源目录扫描间隔，单位秒
                       "method integer,"                    # 同步方式，0-仅新增，1-全同步，2-移动模式
                       "sourceMode integer DEFAULT 0,"      # 源目录同步模式，0-全量，1-快照增量
                       "interval integer,"                  # 同步间隔，单位：分钟
                       "isCron integer DEFAULT 0,"          # 是否使用cron，0-使用interval, 1-使用cron，2-仅手动
                       "year text DEFAULT NULL,"            # 四位数的年份
                       "month text DEFAULT NULL,"           # 1-12月
                       "day text DEFAULT NULL,"             # 1-31日
                       "week text DEFAULT NULL,"            # 1-53
                       "day_of_week text DEFAULT NULL,"     # 0-6
                       "hour text DEFAULT NULL,"            # 0-23
                       "minute text DEFAULT NULL,"          # 0-59
                       "second text DEFAULT NULL,"          # 0-59
                       "start_date text DEFAULT NULL,"      # 开始时间
                       "end_date text DEFAULT NULL,"        # 结束时间
                       "exclude text DEFAULT NULL,"         # 排除无需同步项，类似gitignore语法，英文冒号分隔多个规则
                       "minFileSize integer DEFAULT NULL,"  # 过滤小于该字节数的文件，NULL-不限制
                       "maxFileSize integer DEFAULT NULL,"  # 过滤大于该字节数的文件，NULL-不限制
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ", unique (srcPath, dstPath, openlistId))")
        cursor.execute("create table job_source_snapshot_meta("
                       "jobId integer primary key, initialized integer DEFAULT 0, "
                       "scanTime integer DEFAULT NULL, entryCount integer DEFAULT 0, "
                       "fullScanTime integer DEFAULT NULL, identity text DEFAULT NULL"
                       ")")
        cursor.execute("create table job_source_snapshot("
                       "jobId integer not null, path text not null, isDir integer DEFAULT 0, "
                       "size integer DEFAULT NULL, fingerprint text DEFAULT NULL, "
                       "primary key (jobId, path)"
                       ")")
        cursor.execute("create table job_task("
                       "id integer primary key autoincrement,"
                       "jobId integer,"             # 所属工作id，job.id
                       "status integer DEFAULT 1,"  # 状态，0-等待中，1-进行中，2-成功，3-完成（部分失败），4-因重启而中止，5-超时，6-失败，7-手动终止
                       "errMsg text,"               # 失败原因
                       "runTime integer,"           # 开始时间，秒级时间戳
                       "taskNum text,"              # 结果数量json字符串
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        cursor.execute("create table job_task_item("
                       "id integer primary key autoincrement,"
                       "taskId integer,"            # 所属任务id，job_task.id
                       "srcPath text,"              # 来源路径
                       "dstPath text,"              # 目标路径
                       "isPath integer DEFAULT 0,"  # 是否是目录，0-文件，1-目录
                       "fileName text,"             # 文件名
                       "fileSize integer,"          # 文件大小
                       "type integer,"              # 操作类型，0-复制，1-删除，2-移动
                       "openlistTaskId text,"       # openlist任务id，仅限复制任务，否则为空
                       "rapidUpload integer not null DEFAULT 0,"
                       "originalItemId integer, retryTaskId integer, retryStatus integer, retryProgress real, "
                       "retryErrMsg text, deleteFingerprint text,"
                       "status integer DEFAULT 0,"  # 状态，0-等待中，1-运行中，2-成功，3-取消中，4-已取消，5-出错（将重试），6-失败中
                                                    # ，7-已失败，8-等待重试中，9-等待重试回调执行中
                                                    # 对于删除任务，只有0-等待、2-成功、7-失败
                       "progress real,"             # 进度，仅限复制任务，否则为空
                       "errMsg text,"               # 失败原因
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        _ensure_notify_table(cursor)
        cursor.execute("create table system_config("
                       "key text primary key,"
                       "value text,"
                       "updateTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        cursor.execute("create table media_scraping_job("
                       "id integer primary key autoincrement,"
                       "groupKey text unique,"
                       "taskName text,"
                       "path text,"
                       "openlistId integer,"
                       "openlistName text,"
                       "request text,"
                       "latestTaskId integer,"
                       "status integer DEFAULT 1,"
                       "total integer DEFAULT 0,"
                       "changed integer DEFAULT 0,"
                       "successNum integer DEFAULT 0,"
                       "failNum integer DEFAULT 0,"
                       "skipNum integer DEFAULT 0,"
                       "elapsed real,"
                       "updateTime integer,"
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        cursor.execute("create table media_scraping_task("
                       "id integer primary key autoincrement,"
                       "jobId integer,"
                       "taskName text,"
                       "path text,"
                       "openlistId integer,"
                       "openlistName text,"
                       "status integer DEFAULT 1,"
                       "apply integer DEFAULT 1,"
                       "usedPreviewPlans integer DEFAULT 0,"
                       "total integer DEFAULT 0,"
                       "changed integer DEFAULT 0,"
                       "successNum integer DEFAULT 0,"
                       "failNum integer DEFAULT 0,"
                       "skipNum integer DEFAULT 0,"
                       "elapsed real,"
                       "rootRenames text,"
                       "stdout text,"
                       "stderr text,"
                       "errMsg text,"
                       "request text,"
                       "updateTime integer,"
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        cursor.execute("create table media_scraping_task_item("
                       "id integer primary key autoincrement,"
                       "taskId integer,"
                       "srcPath text,"
                       "targetPath text,"
                       "status integer DEFAULT 0,"
                       "title text,"
                       "year text,"
                       "season text,"
                       "episode text,"
                       "errMsg text,"
                       "createTime integer DEFAULT (strftime('%s', 'now'))"
                       ")")
        initApiKeySchema(cursor)
        jobLinkMapper.initSchema(cursor)
        storageMapper.initSchema(cursor)
        _ensure_history_indexes(cursor)
        conn.commit()
    else:
        try:
            cursor.execute("SELECT sqlVersion FROM user_list limit 1")
            sqlVersion = cursor.fetchone()[0]
        except Exception as e:
            sqlVersion = 0
            if 'sqlVersion' not in str(e):
                import logging
                logger = logging.getLogger()
                logger.exception(e)
        if sqlVersion < cuVersion:
            if sqlVersion < 240731:
                cursor.execute(f"alter table user_list add column sqlVersion integer default {cuVersion}")
                cursor.execute("alter table job_task add column errMsg text")
            if sqlVersion < 240813:
                cursor.execute("alter table job drop column cron")
                cursor.execute("alter table job add column isCron integer DEFAULT 0")
                cursor.execute("alter table job add column year text DEFAULT NULL")
                cursor.execute("alter table job add column month text DEFAULT NULL")
                cursor.execute("alter table job add column day text DEFAULT NULL")
                cursor.execute("alter table job add column week text DEFAULT NULL")
                cursor.execute("alter table job add column day_of_week text DEFAULT NULL")
                cursor.execute("alter table job add column hour text DEFAULT NULL")
                cursor.execute("alter table job add column minute text DEFAULT NULL")
                cursor.execute("alter table job add column second text DEFAULT NULL")
                cursor.execute("alter table job add column start_date text DEFAULT NULL")
                cursor.execute("alter table job add column end_date text DEFAULT NULL")
            if sqlVersion < 240905:
                cursor.execute("alter table job add column exclude text DEFAULT NULL")
            if sqlVersion < 250307:
                cursor.execute("alter table job_task add column taskNum text")
            if sqlVersion < 250416:
                cursor.execute("alter table job add column remark text")
            if sqlVersion < 250520:
                cursor.execute("alter table job_task_item add column isPath integer DEFAULT 0")
            if sqlVersion < 250608:
                cursor.execute("alter table job rename column speed to useCacheT")
                cursor.execute("alter table job add column scanIntervalT integer DEFAULT 0")
                cursor.execute("alter table job add column useCacheS integer DEFAULT 0")
                cursor.execute("alter table job add column scanIntervalS integer DEFAULT 0")
                cursor.execute("update job set scanIntervalT = 10, useCacheT = 0 where useCacheT = 2")
            if sqlVersion < 250609:
                try:
                    cursor.execute("alter table openlist_list rename to list")
                except Exception:
                    pass
            if sqlVersion < 250610:
                cursor.execute("create table if not exists system_config("
                               "key text primary key,"
                               "value text,"
                               "updateTime integer DEFAULT (strftime('%s', 'now'))"
                               ")")
            if sqlVersion < 260629:
                cursor.execute("create table if not exists media_scraping_job("
                               "id integer primary key autoincrement,"
                               "groupKey text unique,"
                               "taskName text,"
                               "path text,"
                               "openlistId integer,"
                               "openlistName text,"
                               "request text,"
                               "latestTaskId integer,"
                               "status integer DEFAULT 1,"
                               "total integer DEFAULT 0,"
                               "changed integer DEFAULT 0,"
                               "successNum integer DEFAULT 0,"
                               "failNum integer DEFAULT 0,"
                               "skipNum integer DEFAULT 0,"
                               "elapsed real,"
                               "updateTime integer,"
                               "createTime integer DEFAULT (strftime('%s', 'now'))"
                               ")")
                cursor.execute("create table if not exists media_scraping_task("
                               "id integer primary key autoincrement,"
                               "jobId integer,"
                               "taskName text,"
                               "path text,"
                               "openlistId integer,"
                               "openlistName text,"
                               "status integer DEFAULT 1,"
                               "apply integer DEFAULT 1,"
                               "usedPreviewPlans integer DEFAULT 0,"
                               "total integer DEFAULT 0,"
                               "changed integer DEFAULT 0,"
                               "successNum integer DEFAULT 0,"
                               "failNum integer DEFAULT 0,"
                               "skipNum integer DEFAULT 0,"
                               "elapsed real,"
                               "rootRenames text,"
                               "stdout text,"
                               "stderr text,"
                               "errMsg text,"
                               "request text,"
                               "updateTime integer,"
                               "createTime integer DEFAULT (strftime('%s', 'now'))"
                               ")")
                cursor.execute("create table if not exists media_scraping_task_item("
                               "id integer primary key autoincrement,"
                               "taskId integer,"
                               "srcPath text,"
                               "targetPath text,"
                               "status integer DEFAULT 0,"
                               "title text,"
                               "year text,"
                               "season text,"
                               "episode text,"
                               "errMsg text,"
                               "createTime integer DEFAULT (strftime('%s', 'now'))"
                               ")")
            if sqlVersion < 260630:
                for sql in [
                    "alter table media_scraping_task add column taskName text",
                    "alter table media_scraping_task add column request text",
                    "alter table media_scraping_task add column updateTime integer",
                ]:
                    try:
                        cursor.execute(sql)
                    except Exception:
                        pass
            if sqlVersion < 260631:
                cursor.execute("create table if not exists media_scraping_job("
                               "id integer primary key autoincrement,"
                               "groupKey text unique,"
                               "taskName text,"
                               "path text,"
                               "openlistId integer,"
                               "openlistName text,"
                               "request text,"
                               "latestTaskId integer,"
                               "status integer DEFAULT 1,"
                               "total integer DEFAULT 0,"
                               "changed integer DEFAULT 0,"
                               "successNum integer DEFAULT 0,"
                               "failNum integer DEFAULT 0,"
                               "skipNum integer DEFAULT 0,"
                               "elapsed real,"
                               "updateTime integer,"
                               "createTime integer DEFAULT (strftime('%s', 'now'))"
                               ")")
                try:
                    cursor.execute("alter table media_scraping_task add column jobId integer")
                except Exception:
                    pass
        if sqlVersion <= cuVersion:
            _reconcile_current_schema(cursor)
            if sqlVersion < cuVersion:
                cursor.execute('update user_list set sqlVersion=?', (cuVersion,))
            conn.commit()
    cursor.close()
    return passwd
