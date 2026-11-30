import time
import threading

from common import commonUtils, config
from common.LNG import G
from mapper import userMapper

"""
密码错误记录，记录错误时间戳
"""
ERR_PWD = {}
_ERR_LOCK = threading.RLock()
ERR_PWD_MAX = 3


def _client_ip(request=None):
    # Use the TCP peer only; forwarded headers are user-controlled unless a trusted
    # proxy integration is explicitly configured (none exists in this service).
    if request is None:
        return 'unknown'
    try:
        peer = request.connection.stream.socket.getpeername()
        return peer[0] or 'unknown'
    except (AttributeError, OSError, IndexError, TypeError):
        return 'unknown'


def checkPwdTime(request=None):
    ip = _client_ip(request)
    timeNow = int(time.time())
    with _ERR_LOCK:
        for source in list(ERR_PWD):
            valid = [stamp for stamp in ERR_PWD[source] if stamp + 300 >= timeNow]
            if valid:
                ERR_PWD[source] = valid
            else:
                del ERR_PWD[source]
        if len(ERR_PWD.get(ip, [])) >= 4:
            raise Exception(G('passwd_wrong_max_time'))


def addPwdError(request=None):
    ip = _client_ip(request)
    with _ERR_LOCK:
        ERR_PWD.setdefault(ip, []).append(int(time.time()))


def clearPwdErrors(clientKey=None):
    with _ERR_LOCK:
        if clientKey is None:
            ERR_PWD.clear()
        else:
            ERR_PWD.pop(str(clientKey), None)


def getUser(userId, userName=None):
    """
    通过用户名获取用户信息
    :param userId: 用户id
    :param userName: 用户名
    :return: 用户信息
    """
    return userMapper.getUserByName(userName) if not userId else userMapper.getUserById(userId)


def checkPwd(userId, passwd, userName=None, request=None):
    """
    检查密码是否正确
    :param userId: 用户id
    :param passwd: 密码
    :param userName: 用户名
    :return: 用户信息
    """
    checkPwdTime(request)
    try:
        user = getUser(userId, userName)
        stored = user['passwd']
        if not commonUtils.verifyPasswd(passwd, stored):
            raise Exception(G('passwd_wrong'))
        if commonUtils.passwdNeedsRehash(stored):
            user = userMapper.updatePasswdIfCurrent(
                user['id'], stored, commonUtils.hashPasswd(passwd))
            if not commonUtils.verifyPasswd(passwd, user['passwd']):
                raise Exception(G('passwd_wrong'))
        return user
    except Exception as e:
        addPwdError(request)
        raise e


def editPasswd(userId, passwd, oldPasswd, request=None):
    """
    修改密码
    :param userId: 用户id
    :param passwd: 新密码
    :param oldPasswd: 旧密码
    """
    user = checkPwd(userId, oldPasswd, request=request)
    updated = userMapper.updatePasswdIfCurrent(
        userId, user['passwd'], commonUtils.hashPasswd(passwd))
    if not commonUtils.verifyPasswd(passwd, updated['passwd']):
        raise Exception(G('passwd_wrong'))


def editUserName(userId, name):
    if not isinstance(name, str) or not name.isprintable():
        raise ValueError(G('invalid_username'))
    name = name.strip()
    if not 1 <= len(name) <= 64:
        raise ValueError(G('invalid_username'))
    return userMapper.renameUser(userId, name)


def resetPasswd(userName, key, passwd=None):
    """
    重置密码
    :param userName: 用户名
    :param key: 加密字符串
    :param passwd: 新密码
    :return:
    """
    cfg = config.getConfig()
    user = userMapper.getUserByName(userName.strip())
    if key.strip() != cfg['server']['passwdStr']:
        raise Exception(G('key_wrong'))
    if passwd is None:
        passwd = commonUtils.generatePasswd(8)
        userMapper.resetPasswd(user['id'], commonUtils.hashPasswd(passwd))
        return passwd
    userMapper.resetPasswd(user['id'], commonUtils.hashPasswd(passwd.strip()))


def resetPrimaryPasswd():
    """Reset the primary account password for the authenticated Android shell only."""
    user = userMapper.getPrimaryUser()
    passwd = commonUtils.generatePasswd(8)
    userMapper.resetPasswd(user['id'], commonUtils.hashPasswd(passwd))
    with _ERR_LOCK:
        ERR_PWD.clear()
    return {'userName': user['userName'], 'passwd': passwd}
