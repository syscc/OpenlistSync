"""
@Author：dr34m
@Date  ：2024/7/8 16:52 
"""
from common import sqlBase
from common.LNG import G


_EXTERNAL = "engineType='openlist' and coalesce(systemKey,'')='' and protected=0"


def validateId(value):
    if type(value) is not int and not (isinstance(value, str) and value.isascii() and value.isdecimal()):
        raise ValueError('invalid engine or mount ID')
    value = int(value)
    if not 0 < value <= 2**63 - 1:
        raise ValueError('invalid engine or mount ID')
    return value


def isExternal(row):
    return row.get('engineType', 'openlist') == 'openlist' and not row.get('systemKey') and not row.get('protected')


def requireExternal(row):
    if not isExternal(row):
        raise ValueError('an external OpenList engine is required')
    return row


def getOpenlistList():
    return sqlBase.fetchall_to_table("select * from list")


def getOpenlistById(openlistId):
    rst = sqlBase.fetchall_to_table("select * from list where id=?", (validateId(openlistId),))
    if rst:
        return rst[0]
    else:
        raise Exception(G('openlist_not_found'))


def getExternalOpenlistById(openlistId):
    return requireExternal(getOpenlistById(openlistId))


def getExternalOpenlistList():
    return [row for row in getOpenlistList() if isExternal(row)]


def addOpenlist(openlist):
    return sqlBase.execute_insert("insert into list (remark, url, userName, token, copyConcurrency, engineType, systemKey, protected) "
                                  "values (:remark, :url, :userName, :token, :copyConcurrency, 'openlist', NULL, 0)",
                                  {'copyConcurrency': 5, **openlist})


def updateOpenlist(openlist):
    _changeExternal("update list set remark=:remark, url=:url"
                    + (", token=:token, userName=:userName" if 'token' in openlist else '')
                    + (", copyConcurrency=:copyConcurrency" if 'copyConcurrency' in openlist else ''), openlist,
                    invalidateSnapshots='token' in openlist)


def removeOpenlist(openlistId):
    _changeExternal('delete from list', {'id': openlistId}, invalidateSnapshots=True)


def updateCopyConcurrency(openlistId, value):
    _changeExternal('update list set copyConcurrency=:value', {'id': openlistId, 'value': value})


@sqlBase.connect_sql
def _changeExternal(conn, statement, values, invalidateSnapshots=False):
    cursor = conn.execute(f'{statement} where id=:id and {_EXTERNAL}', {**values, 'id': validateId(values['id'])})
    if cursor.rowcount != 1:
        raise ValueError('system engine is protected or engine no longer exists')
    if invalidateSnapshots:
        from mapper.storageMapper import _invalidateSnapshots
        _invalidateSnapshots(conn, values['id'])
    conn.commit()
