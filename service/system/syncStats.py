"""Best-effort anonymous counters; reporting never blocks synchronization."""
import json
import ssl
import threading
from contextlib import closing
from http.client import HTTPSConnection

import certifi

from common.config import anonymousStatsConsent, startAnonymousStatsRequest

_slots = threading.BoundedSemaphore(2)


def _send(successful, consent):
    try:
        if anonymousStatsConsent() != consent:
            return
        files = byte_count = 0
        for item in successful:
            if item.get('status') == 2 and item.get('isPath') == 0 and item.get('type') in (0, 2):
                files += 1
                byte_count += item.get('fileSize') or 0
        if not files:
            return
        context = ssl.create_default_context(cafile=certifi.where())
        with closing(HTTPSConnection('taoapi.dr34m.cn', timeout=5, context=context)) as connection:
            # Neither the TLS handshake nor the response wait should delay opt-out.
            if anonymousStatsConsent() != consent:
                return
            connection.connect()
            body = json.dumps({'files': files, 'bytes': byte_count})
            if startAnonymousStatsRequest(consent, lambda: connection.request(
                    'POST', '/v1/stats', body=body, headers={'Content-Type': 'application/json'})):
                connection.getresponse().close()
    except Exception:
        pass  # Never retry, log, or affect the completed task.
    finally:
        _slots.release()


def report(successful):
    consent = anonymousStatsConsent()
    if not successful or consent is None or not _slots.acquire(False):
        return
    try:
        threading.Thread(target=_send, args=(iter(successful), consent),
                         name='sync-stats', daemon=True).start()
    except Exception:
        _slots.release()
