import threading

from common import sqlBase
from common.LNG import G

# 用户列表，key为uId-{user_list.id}，value为用户字典
users = {}
_users_lock = threading.RLock()


def getUserByName(name):
    with _users_lock:
        for item in users.values():
            if item['userName'] == name:
                return item
        userList = sqlBase.fetchall_to_table("select * from user_list where userName = ?", (name,))
        if userList:
            user = userList[0]
            users[f"uId-{user['id']}"] = user
            return user
    raise Exception(G('user_not_found'))


def getUserById(userId):
    userKey = f"uId-{userId}"
    with _users_lock:
        if userKey in users:
            return users[userKey]
        return reloadUser(userId)


def reloadUser(userId):
    with _users_lock:
        userList = sqlBase.fetchall_to_table("select * from user_list where id = ?", (userId,))
        if userList:
            user = userList[0]
            users[f"uId-{user['id']}"] = user
            return user
    raise Exception(G('user_not_found'))


def renameUser(userId, userName):
    """Atomically rename one account; reject concurrent and pre-existing duplicates."""
    @sqlBase.connect_sql
    def update(conn):
        cursor = conn.cursor()
        try:
            cursor.execute('begin immediate')
            cursor.execute('select id from user_list where userName=? and id<>? limit 1', (userName, userId))
            if cursor.fetchone():
                raise Exception(G('user_name_exists'))
            cursor.execute('update user_list set sessionEpoch=sessionEpoch+(userName<>?), '
                           'userName=? where id=?', (userName, userName, userId))
            if cursor.rowcount != 1:
                raise Exception(G('user_not_found'))
            conn.commit()
        finally:
            cursor.close()

    with _users_lock:
        update()
        userKey = f"uId-{userId}"
        users.pop(userKey, None)
        return reloadUser(userId)


def getPrimaryUser():
    userList = sqlBase.fetchall_to_table("select * from user_list order by id asc limit 1")
    if userList:
        user = userList[0]
        users[f"uId-{user['id']}"] = user
        return user
    raise Exception(G('user_not_found'))


def resetPasswd(userId, passwd):
    with _users_lock:
        sqlBase.execute_update("update user_list set passwd = ? where id = ?", (passwd, userId))
        userKey = f"uId-{userId}"
        if userKey in users:
            users[userKey]['passwd'] = passwd


def updatePasswdIfCurrent(userId, expected, replacement):
    """Atomically upgrade a verified digest without racing a password reset/change."""
    @sqlBase.connect_sql
    def update(conn):
        cursor = conn.cursor()
        cursor.execute("update user_list set passwd = ? where id = ? and passwd = ?",
                       (replacement, userId, expected))
        changed = cursor.rowcount == 1
        conn.commit()
        cursor.close()
        return changed

    with _users_lock:
        update()
        return reloadUser(userId)
