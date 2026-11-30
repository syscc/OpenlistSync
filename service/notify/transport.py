import logging
from contextvars import ContextVar

import requests

from common.LNG import G


# urllib3 logs request paths (including device keys and access tokens) at DEBUG.
_in_notification = ContextVar('in_notification', default=False)


def _outside_notification(record):
    return not _in_notification.get()


for _name in ('connectionpool', 'connection', 'poolmanager', 'response', 'util.retry'):
    logging.getLogger('urllib3.' + _name).addFilter(_outside_notification)


def safe_request(request_func, *args, **kwargs):
    token = _in_notification.set(True)
    try:
        return request_func(*args, allow_redirects=False, **kwargs)
    except (requests.RequestException, ValueError):
        # Request exceptions may contain the URL, token or headers.
        raise ValueError(G('notify_request_failed')) from None
    finally:
        _in_notification.reset(token)


def check_status(response):
    if not 200 <= response.status_code < 300:
        raise ValueError(G('notify_response_invalid'))


def response_json(response):
    check_status(response)
    try:
        result = response.json()
    except ValueError:
        raise ValueError(G('notify_response_invalid')) from None
    if not isinstance(result, dict):
        raise ValueError(G('notify_response_invalid'))
    return result
