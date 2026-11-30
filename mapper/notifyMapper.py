from common import sqlBase


def getNotifyList(needEnable=False):
    """
    获取通知配置列表
    :param needEnable:
    :return:
    """
    return sqlBase.fetchall_to_table(f"select * from notify{' where enable = 1' if needEnable else ''}")


def addNotify(notify):
    """
    新增通知配置
    :param notify:
    :return:
    """
    sqlBase.execute_insert("insert into notify(enable, method, params, onlyFailed, remark) "
                           "values (:enable, :method, :params, :onlyFailed, :remark)", notify)


def editNotify(notify):
    """
    编辑通知配置
    :param notify:
    :return:
    """
    fields = ['enable', 'method', 'params'] + [k for k in ('onlyFailed', 'remark') if k in notify]
    assignments = ', '.join(f'{key}=:{key}' for key in fields)
    sqlBase.execute_update(f"update notify set {assignments} where id=:id", notify)


def updateNotifyStatus(notifyId, enable):
    """
    更新通知配置状态
    :param notifyId:
    :param enable:
    :return:
    """
    sqlBase.execute_update("update notify set enable=? where id=?", (enable, notifyId))


def deleteNotify(notifyId):
    """
    删除通知配置
    :param notifyId:
    :return:
    """
    sqlBase.execute_update("delete from notify where id=?", (notifyId,))