from urllib.parse import urlsplit, urlunsplit

from common.LNG import G
from common.config import getConfig
from mapper import openlistMapper
from service.engine import engineService
from service.openlist.openlistClient import OpenListClient


def _publicUrl(url):
    if not url:
        return url
    # A legacy URL can contain userinfo or a signed query. Neither belongs in a listing.
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc.rsplit('@', 1)[-1], parts.path, '', ''))
    except ValueError:
        return ''


def getClientList():
    fields = ('id', 'remark', 'userName', 'createTime', 'engineType', 'systemKey', 'protected', 'copyConcurrency')
    return [{**{key: row[key] for key in fields if key in row}, 'url': _publicUrl(row['url'])}
            for row in openlistMapper.getOpenlistList()]


def getClientById(openlistId):
    return engineService.getClientById(openlistId)


def updateClient(openlist):
    openlistId = openlistMapper.validateId(openlist['id'])
    with engineService.engineLock(openlistId):
        old = openlistMapper.getExternalOpenlistById(openlistId)
        openlistMapper.requireExternal(openlist)
        value = openlist.get('copyConcurrency', old['copyConcurrency'])
        value = engineService.validateCopyConcurrency(value)
        if 'copyConcurrency' in openlist and set(openlist) - {'__user', '__lang'} <= {'id', 'copyConcurrency'}:
            engineService.updateCopyConcurrency(openlistId, value)
            return
        url = openlist['url'].rstrip('/')
        if url == _publicUrl(old['url']):
            url = old['url']
        token = (openlist.get('token') or '').strip()
        data = {'id': openlistId, 'remark': openlist['remark'] or None, 'url': url, 'copyConcurrency': value}
        if data['remark'] is not None and not data['remark'].strip():
            data['remark'] = None
        client = None
        if url != old['url'] or token:
            engineService.requireIdle(openlistId)
            if not token:
                raise ValueError(G('without_token'))
            client = OpenListClient(url, token, openlistId)
            data.update(token=token, userName=client.user)
        limiter = engineService.getCopyLimiter(openlistId)
        try:
            limiter.resize(value, lambda: openlistMapper.updateOpenlist(data))
            if client is not None:
                engineService.replaceClient(openlistId, client)
                client = None
        finally:
            if client is not None:
                client.close()


def addClient(openlist):
    openlistMapper.requireExternal(openlist)
    url = openlist['url'].rstrip('/')
    token = openlist['token'].strip()
    value = engineService.validateCopyConcurrency(openlist.get('copyConcurrency', getConfig()['server'].get('max_copy', 5)))
    client = OpenListClient(url, token)
    try:
        openlistMapper.addOpenlist({
            'remark': openlist['remark'] if (openlist['remark'] or '').strip() else None,
            'url': url, 'userName': client.user, 'token': token, 'copyConcurrency': value,
        })
    finally:
        client.close()


def removeClient(openlistId):
    openlistId = openlistMapper.validateId(openlistId)
    with engineService.engineLock(openlistId):
        engineService.requireIdle(openlistId)
        openlistMapper.removeOpenlist(openlistId)
        engineService.invalidateClient(openlistId)
        engineService.copyLimiters.pop(openlistId, None)


def getChildPath(openlistId, path):
    return getClientById(openlistId).filePathList(path)


def mkdir(openlistId, path):
    return getClientById(openlistId).mkdir(path)
