import re

import requests

from common.LNG import G
from service.notify.transport import response_json, safe_request


def send(sendKey, title, timeout, content=''):
    params = {
        'title': title,
        'desp': content
    }
    # 判断 sendKey 是否以 'sctp' 开头，并提取数字构造 URL
    if sendKey.startswith('sctp'):
        match = re.match(r'sctp(\d+)t', sendKey)
        if match:
            num = match.group(1)
            url = f'https://{num}.push.ft07.com/send/{sendKey}.send'
            params['tags'] = 'OpenListSync'
        else:
            raise ValueError(G('notify_response_invalid'))
    else:
        url = f'https://sctapi.ftqq.com/{sendKey}.send'

    headers = {
        'Content-Type': 'application/json;charset=utf-8'
    }
    result = response_json(safe_request(requests.post, url, json=params, headers=headers, timeout=timeout))
    if result.get('code') != 0:
        raise ValueError(G('notify_response_invalid'))
