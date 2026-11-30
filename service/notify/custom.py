import json
import re
from urllib.parse import quote, urlencode, urlsplit

import requests

from common.LNG import G
from service.notify.transport import check_status, response_json, safe_request


TOKENS = re.compile(r'\$(title|content)\b')
METHODS = ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD')
CONTENT_TYPES = ('application/json', 'application/x-www-form-urlencoded', 'text/plain')


def httpUrl(value):
    if isinstance(value, str) and not any(c.isspace() or c == '\\' or ord(c) < 32 for c in value):
        try:
            parsed = urlsplit(value)
            if (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None
                    and not parsed.fragment and '$' not in parsed.netloc
                    and (parsed.port is None or 0 < parsed.port <= 65535)):
                return value
        except ValueError:
            pass
    raise ValueError(G('notify_config_invalid'))


def fields(value, parse_values=True):
    if value in ('', None):
        return {}
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise ValueError(G('notify_config_invalid'))
    if value.lstrip().startswith('{'):
        try:
            return json.loads(value)
        except ValueError:
            raise ValueError(G('notify_config_invalid')) from None
    result = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        key, separator, val = line.partition(':')
        if not separator or not key.strip():
            raise ValueError(G('notify_config_invalid'))
        val = val.strip()
        if parse_values:
            try:
                val = json.loads(val)
            except ValueError:
                pass
        result[key.strip()] = val
    return result


def render(value, title, content):
    if isinstance(value, str):
        return TOKENS.sub(lambda m: title if m[1] == 'title' else content, value)
    if isinstance(value, dict):
        return {key: render(item, title, content) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, title, content) for item in value]
    return value


def validate(params):
    httpUrl(params.get('url'))
    if params.get('method') not in METHODS or params.get('contentType') not in CONTENT_TYPES:
        raise ValueError(G('notify_config_invalid'))
    for key, value in fields(params.get('headers'), False).items():
        if (not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                or not isinstance(value, str) or '\r' in value or '\n' in value):
            raise ValueError(G('notify_config_invalid'))
    body = params.get('body', '')
    if not isinstance(body, str):
        raise ValueError(G('notify_config_invalid'))
    if params['contentType'] != 'text/plain':
        fields(body)


def send(params, title, content, timeout):
    url = TOKENS.sub(lambda m: quote(title if m[1] == 'title' else content, safe=''), params['url'])
    headers = {key.lower(): val for key, val in fields(params.get('headers'), False).items()}
    headers['content-type'] = params['contentType'] + '; charset=utf-8'
    body = params.get('body', '')
    if body and params['contentType'] != 'text/plain':
        values = render(fields(body), title, content)
        body = (json.dumps(values, ensure_ascii=False) if params['contentType'] == 'application/json'
                else urlencode(values, doseq=True))
    else:
        body = render(body, title, content)
    check_status(safe_request(requests.request, params['method'], url, headers=headers,
                              data=body.encode('utf-8'), timeout=timeout))


def barkUrl(params):
    push = params.get('push')
    if not isinstance(push, str) or not push.strip():
        raise ValueError(G('notify_config_invalid'))
    push = push.strip()
    if params.get('level') not in (None, '', 'passive', 'active', 'timeSensitive', 'critical'):
        raise ValueError(G('notify_config_invalid'))
    archive = params.get('isArchive')
    if archive is not None and not (type(archive) is int and archive in (0, 1)):
        raise ValueError(G('notify_config_invalid'))
    if re.fullmatch(r'[A-Za-z0-9_-]+', push):
        return 'https://api.day.app/' + push
    return httpUrl(push)


def sendBark(params, title, content, timeout):
    data = {'title': title, 'body': content}
    for key in ('group', 'sound', 'icon', 'level', 'url', 'isArchive'):
        if params.get(key) not in (None, ''):
            data[key] = params[key]
    result = response_json(safe_request(requests.post, barkUrl(params), json=data, timeout=timeout))
    if result.get('code') != 200:
        raise ValueError(G('notify_response_invalid'))
