import requests

from common.LNG import G
from service.notify.custom import httpUrl
from service.notify.transport import response_json, safe_request


PUSHPLUS_URL = 'https://www.pushplus.plus/send'
PUSHDEER_URL = 'https://api2.pushdeer.com/message/push'
PUSHPLUS_TEMPLATES = ('html', 'txt', 'json', 'markdown', 'cloudMonitor', 'jenkins', 'route', 'pay')
PUSHPLUS_CHANNELS = ('wechat', 'webhook', 'cp', 'mail', 'sms')


def requiredText(params, key):
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(G('notify_config_invalid'))
    return value.strip()


def pushPlusData(params, title='', content=''):
    data = {'token': requiredText(params, 'token'), 'title': title, 'content': content,
            'template': params.get('template') or 'html', 'channel': params.get('channel') or 'wechat'}
    if data['template'] not in PUSHPLUS_TEMPLATES or data['channel'] not in PUSHPLUS_CHANNELS:
        raise ValueError(G('notify_config_invalid'))
    for key in ('topic', 'webhook', 'callbackUrl', 'to'):
        value = params.get(key)
        if value not in (None, ''):
            if not isinstance(value, str):
                raise ValueError(G('notify_config_invalid'))
            if value.strip():
                data[key] = value.strip()
    if data.get('callbackUrl'):
        httpUrl(data['callbackUrl'])
    return data


def pushDeerUrl(params):
    requiredText(params, 'pushkey')
    url = params.get('url')
    if url is not None and not isinstance(url, str):
        raise ValueError(G('notify_config_invalid'))
    return httpUrl((url or '').strip() or PUSHDEER_URL)


def sendPushPlus(params, title, content, timeout):
    data = pushPlusData(params, title, content)
    result = response_json(safe_request(requests.post, PUSHPLUS_URL, json=data, timeout=timeout))
    if result.get('code') != 200:
        raise ValueError(G('notify_response_invalid'))


def sendPushDeer(params, title, content, timeout):
    data = {'pushkey': requiredText(params, 'pushkey'), 'text': title, 'desp': content, 'type': 'markdown'}
    result = response_json(safe_request(requests.post, pushDeerUrl(params), data=data, timeout=timeout))
    details = result.get('content')
    targets = details.get('result') if isinstance(details, dict) else None
    if type(result.get('code')) is not int or result['code'] != 0 or not isinstance(targets, list) or not targets:
        raise ValueError(G('notify_response_invalid'))
