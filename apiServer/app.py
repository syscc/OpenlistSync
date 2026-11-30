"""Optional standalone OAuth service. No integration with the main application."""
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlparse

import requests
import tornado.ioloop
import tornado.web
try:
    import qrcode
except ImportError:  # install apiServer/requirements.txt for QR rendering
    qrcode = None

DEFAULT_AUTHORIZE_URL = "https://openapi.alipan.com/oauth/authorize"
DEFAULT_TOKEN_URL = "https://openapi.alipan.com/oauth/access_token"
DEFAULT_QR_AUTHORIZE_URL = "https://openapi.alipan.com/oauth/authorize/qrcode"
DEFAULT_QR_STATUS_URL = "https://openapi.alipan.com/oauth/qrcode/{sid}/status"
DEFAULT_SCOPE = "user:base,file:all:read,file:all:write"


def _url(name, value, allow_loopback=False):
    value = str(value or "").strip().rstrip("/")
    parsed = urlparse(value)
    loopback = allow_loopback and parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (parsed.scheme != "https" and not loopback) or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid " + name)
    return value


def load_config(env=None):
    env = os.environ if env is None else env
    base = _url("AUTH_PUBLIC_BASE_URL", env.get("AUTH_PUBLIC_BASE_URL"), allow_loopback=True)
    callback = _url("AUTH_CALLBACK_URL", env.get("AUTH_CALLBACK_URL") or base + "/v1/aliyun/callback", allow_loopback=True)
    client_id, client_secret = env.get("AUTH_CLIENT_ID", "").strip(), env.get("AUTH_CLIENT_SECRET", "").strip()
    signing_secret = env.get("AUTH_SIGNING_SECRET", "").strip()
    if not client_id or not client_secret:
        raise ValueError("AUTH_CLIENT_ID and AUTH_CLIENT_SECRET are required")
    if len(signing_secret) < 32:
        raise ValueError("AUTH_SIGNING_SECRET must contain at least 32 characters")
    return {
        "server": {
            "host": env.get("AUTH_HOST", "127.0.0.1"),
            "port": int(env.get("AUTH_PORT", "8030")),
            "ttl": max(60, min(int(env.get("AUTH_SESSION_TTL", "300")), 1800)),
            "max_sessions": max(1, int(env.get("AUTH_MAX_SESSIONS", "10"))),
        },
        "aliyun": {
            "client_id": client_id, "client_secret": client_secret,
            "signing_secret": signing_secret, "callback_url": callback,
            "authorize_url": _url("AUTH_AUTHORIZE_URL", env.get("AUTH_AUTHORIZE_URL", DEFAULT_AUTHORIZE_URL)),
            "token_url": _url("AUTH_TOKEN_URL", env.get("AUTH_TOKEN_URL", DEFAULT_TOKEN_URL)),
            "qr_authorize_url": _url("AUTH_QR_AUTHORIZE_URL", env.get("AUTH_QR_AUTHORIZE_URL", DEFAULT_QR_AUTHORIZE_URL)),
            "qr_status_url": _url("AUTH_QR_STATUS_URL", env.get("AUTH_QR_STATUS_URL", DEFAULT_QR_STATUS_URL)),
            "scope": env.get("AUTH_SCOPE", DEFAULT_SCOPE),
        },
    }


def _qr_data_url(value):
    if qrcode is None:
        raise RuntimeError("Install apiServer/requirements.txt to enable QR rendering")
    image = qrcode.make(value)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _json(response):
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


class OAuthClient:
    def __init__(self, config, session=None):
        self.config = config
        self.session = session or requests.Session()

    def _request(self, method, url, **kwargs):
        # Never forward client credentials or auth codes to a redirect target.
        response = self.session.request(method, url, allow_redirects=False, timeout=(15, 45), **kwargs)
        if response.status_code >= 300:
            raise RuntimeError("OAuth provider request failed (HTTP {})".format(response.status_code))
        return _json(response)

    def authorization_url(self, state):
        values = {"client_id": self.config["client_id"], "redirect_uri": self.config["callback_url"], "scope": self.config["scope"], "response_type": "code", "state": state}
        return self.config["authorize_url"] + "?" + urlencode(values)

    def create_qr_session(self):
        data = self._request("POST", self.config["qr_authorize_url"], json={
            "client_id": self.config["client_id"], "client_secret": self.config["client_secret"],
            "scopes": [v for v in self.config["scope"].split(",") if v], "width": 480, "height": 480,
        })
        data = data.get("data") if isinstance(data.get("data"), dict) else data
        sid = str(data.get("sid") or "")
        if not sid:
            raise RuntimeError("OAuth provider returned an invalid QR session")
        return {"sid": sid, "authorization_url": "https://www.aliyundrive.com/o/oauth/authorize?" + urlencode({"sid": sid})}

    def qr_status(self, sid):
        from urllib.parse import quote
        data = self._request("GET", self.config["qr_status_url"].format(sid=quote(str(sid), safe="")))
        data = data.get("data") if isinstance(data.get("data"), dict) else data
        return {"status": str(data.get("status") or ""), "auth_code": str(data.get("authCode") or data.get("auth_code") or "")}

    def exchange_code(self, code):
        return self._tokens({"grant_type": "authorization_code", "code": code, "redirect_uri": self.config["callback_url"]})

    def refresh(self, refresh_token, proof):
        expected = self._proof(refresh_token)
        if not isinstance(proof, str) or not proof.isascii() or not hmac.compare_digest(expected, proof):
            raise PermissionError("invalid refresh proof")
        return self._tokens({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def _tokens(self, payload):
        data = self._request("POST", self.config["token_url"], json={"client_id": self.config["client_id"], "client_secret": self.config["client_secret"], **payload})
        access = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or payload.get("refresh_token") or "")
        if not access or not refresh:
            raise RuntimeError("OAuth provider returned incomplete tokens")
        return {"access_token": access, "refresh_token": refresh, "expires_in": int(data.get("expires_in") or data.get("expire_in") or 7200), "token_type": str(data.get("token_type") or "Bearer"), "refresh_proof": self._proof(refresh)}

    def _proof(self, token):
        return hmac.new(self.config["signing_secret"].encode(), token.encode(), hashlib.sha256).hexdigest()


@dataclass
class AuthSession:
    session_id: str
    state: str
    poll_token: str
    client_ip: str
    expires_at: float
    status: str = "pending"
    tokens: dict = None
    error: str = ""
    claimed: bool = False
    provider_sid: str = ""
    provider_status: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    provider_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class SessionStore:
    def __init__(self, ttl=300, max_sessions_per_ip=10, max_sessions=10000, clock=time.time):
        self.ttl, self.max_sessions_per_ip, self.max_sessions, self.clock = ttl, max_sessions_per_ip, max_sessions, clock
        self.sessions, self.states = {}, {}
        self.lock = threading.Lock()

    def _cleanup(self, now):
        for key, item in list(self.sessions.items()):
            if item.expires_at <= now or item.claimed:
                self.sessions.pop(key, None)
                self.states.pop(item.state, None)

    def create(self, ip):
        with self.lock:
            now = self.clock(); self._cleanup(now)
            if len(self.sessions) >= self.max_sessions or sum(s.client_ip == ip for s in self.sessions.values()) >= self.max_sessions_per_ip:
                raise RuntimeError("too many active authorization sessions")
            item = AuthSession(secrets.token_urlsafe(24), secrets.token_urlsafe(32), secrets.token_urlsafe(32), ip, now + self.ttl)
            self.sessions[item.session_id] = item
            return item

    def get(self, session_id, token=None):
        with self.lock:
            self._cleanup(self.clock()); item = self.sessions.get(session_id)
        if not item: raise KeyError("authorization session not found or expired")
        if token is not None and (not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(item.poll_token, token)):
            raise PermissionError("invalid authorization session token")
        return item

    def enable_callback(self, item):
        with self.lock:
            self._cleanup(self.clock())
            if self.sessions.get(item.session_id) is not item or item.provider_sid:
                raise KeyError('authorization session expired or not in callback mode')
            self.states[item.state] = item.session_id

    def begin_callback(self, state):
        with self.lock:
            self._cleanup(self.clock())
            ident = self.states.get(state)
            item = self.sessions.get(ident)
            if item is None or item.provider_sid or item.status != 'pending':
                raise KeyError('unknown or completed callback')
            self.states.pop(state)
            return item

    def expire(self):
        with self.lock:
            self._cleanup(self.clock())

    def complete(self, item, tokens):
        self.get(item.session_id)  # Discard an expired result, even after a slow exchange.
        with item.lock:
            if item.status != "pending": raise RuntimeError("authorization session is already completed")
            item.tokens, item.status = dict(tokens), "authorized"
        return item

    def fail(self, item, message):
        with item.lock:
            if item.status == "pending": item.status, item.error = "error", str(message)[:200]

    def claim(self, session_id, token):
        item = self.get(session_id, token)
        with item.lock:
            if item.claimed: raise KeyError("authorization result was already claimed")
            if item.status == "error": raise RuntimeError("authorization failed")
            if item.status != "authorized" or not item.tokens: return None
            result = dict(item.tokens); item.tokens = None; item.claimed = True
        with self.lock: self.states.pop(item.state, None)
        return result


class BaseHandler(tornado.web.RequestHandler):
    def initialize(self, oauth, store): self.oauth, self.store = oauth, store
    def log_exception(self, typ, value, tb):
        # Tornado's default exception logger may include the callback query.
        logging.getLogger(__name__).warning('OAuth handler: %s', typ.__name__)

    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")
        self.set_header("X-Content-Type-Options", "nosniff")
        self.set_header("Referrer-Policy", "no-referrer")
    def json(self, status, data):
        self.set_status(status); self.set_header("Content-Type", "application/json; charset=utf-8"); self.finish(json.dumps(data))
    def write_error(self, status_code, **kwargs): self.json(status_code, {"code": status_code, "message": "request failed"})
    def body_json(self):
        try: data = json.loads(self.request.body or b"{}")
        except (ValueError, TypeError): raise tornado.web.HTTPError(400)
        if not isinstance(data, dict): raise tornado.web.HTTPError(400)
        return data


class HealthHandler(BaseHandler):
    def get(self): self.json(200, {"status": "ok", "service": "oauth"})


class SessionsHandler(BaseHandler):
    async def post(self):
        try: item = self.store.create(self.request.remote_ip or "unknown")
        except RuntimeError: raise tornado.web.HTTPError(429)
        try:
            qr = await tornado.ioloop.IOLoop.current().run_in_executor(None, self.oauth.create_qr_session)
            item.provider_sid = qr["sid"]; url = qr["authorization_url"]; mode = "qrcode"
        except Exception:
            url = self.oauth.authorization_url(item.state); mode = "callback"
            self.store.enable_callback(item)
        qr_code = await tornado.ioloop.IOLoop.current().run_in_executor(None, _qr_data_url, url)
        self.json(201, {"session_id": item.session_id, "poll_token": item.poll_token, "status": item.status,
                        "authorization_url": url, "qr_code": qr_code, "expires_in": max(0, int(item.expires_at-time.time())),
                        "poll_interval": 2, "mode": mode})


class SessionHandler(BaseHandler):
    async def get(self, session_id):
        try: item = self.store.get(session_id, self.request.headers.get("X-Authorization-Session", ""))
        except PermissionError: raise tornado.web.HTTPError(403)
        except KeyError: raise tornado.web.HTTPError(404)
        if item.provider_sid and item.status == "pending":
            await tornado.ioloop.IOLoop.current().run_in_executor(None, self._advance, item)
        with item.lock:
            result = {"status": item.status, "expires_in": max(0, int(item.expires_at-time.time()))}
            if item.error: result["message"] = item.error
            if item.provider_status: result["provider_status"] = item.provider_status
        self.json(200, result)

    def _advance(self, item):
        with item.provider_lock:
            if item.status != "pending": return
            try:
                result = self.oauth.qr_status(item.provider_sid); status = result["status"].lower()
                if status in {'loginfailed', 'failed', 'expired', 'canceled'}:
                    self.store.fail(item, 'authorization failed or expired')
                elif status in {'loginsuccess', 'success'} and result['auth_code']:
                    self.store.complete(item, self.oauth.exchange_code(result['auth_code']))
            except Exception: logging.getLogger(__name__).warning("OAuth QR status request failed")


class ClaimHandler(BaseHandler):
    def post(self, session_id):
        try: result = self.store.claim(session_id, self.request.headers.get("X-Authorization-Session", ""))
        except PermissionError: raise tornado.web.HTTPError(403)
        except KeyError: raise tornado.web.HTTPError(404)
        except RuntimeError: raise tornado.web.HTTPError(400)
        if result is None: self.json(202, {"status": "pending"}); return
        self.json(200, {"status": "authorized", "client_id": self.oauth.config["client_id"], **result})


class CallbackHandler(BaseHandler):
    async def get(self):
        state, error, code = self.get_query_argument("state", ""), self.get_query_argument("error", ""), self.get_query_argument("code", "")
        if not state or not (error or code):
            raise tornado.web.HTTPError(400)
        try:
            item = self.store.begin_callback(state)
        except KeyError:
            raise tornado.web.HTTPError(400)
        if error:
            with item.lock:
                item.status, item.error = 'error', 'authorization denied'
            self.finish('Authorization failed. Return to the client.')
            return
        try:
            tokens = await tornado.ioloop.IOLoop.current().run_in_executor(None, self.oauth.exchange_code, code)
            self.store.complete(item, tokens)
        except KeyError:
            raise tornado.web.HTTPError(410) from None
        except Exception:
            with item.lock:
                item.status, item.error = 'error', 'authorization failed'
            raise tornado.web.HTTPError(502) from None
        self.finish("Authorization completed. You can return to the client.")


class RefreshHandler(BaseHandler):
    async def post(self):
        body = self.body_json(); token = str(body.get("refresh_token") or "").strip(); proof = str(body.get("refresh_proof") or "").strip()
        if not token or len(token) > 8192 or len(proof) != 64 or any(c not in '0123456789abcdef' for c in proof):
            raise tornado.web.HTTPError(400)
        try: result = await tornado.ioloop.IOLoop.current().run_in_executor(None, self.oauth.refresh, token, proof)
        except PermissionError: raise tornado.web.HTTPError(403)
        except Exception:
            logging.getLogger(__name__).warning("OAuth token refresh failed")
            raise tornado.web.HTTPError(502)
        self.json(200, result)


def make_app(config, oauth=None, store=None, stats_store=None):
    oauth = oauth or OAuthClient(config["aliyun"]); server = config["server"]
    store = store or SessionStore(ttl=server['ttl'], max_sessions=server['max_sessions'])
    args = {"oauth": oauth, "store": store}
    routes = [
        (r"/health", HealthHandler, args), (r"/v1/aliyun/sessions", SessionsHandler, args),
        (r"/v1/aliyun/sessions/([^/]+)", SessionHandler, args),
        (r"/v1/aliyun/sessions/([^/]+)/claim", ClaimHandler, args),
        (r"/v1/aliyun/callback", CallbackHandler, args),
        (r"/v1/aliyun/token/refresh", RefreshHandler, args),
    ]
    if stats_store is not None:
        try:
            from apiServer.sync_stats import StatsHandler
        except ImportError:  # Support `python app.py` from this directory.
            from sync_stats import StatsHandler
        routes.append((r"/v1/stats", StatsHandler, {"store": stats_store}))
    return tornado.web.Application(routes, debug=False, max_body_size=65536, log_function=lambda handler: logging.getLogger(__name__).info(
        'OAuth HTTP %s %s', handler.request.method, handler.get_status()))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    if qrcode is None:
        raise RuntimeError('Install apiServer/requirements.txt in the standalone service environment')
    server = config['server']
    store = SessionStore(ttl=server['ttl'], max_sessions=server['max_sessions'])
    tornado.ioloop.PeriodicCallback(store.expire, 30000).start()
    stats_store = None
    stats_database = os.environ.get('STATS_DB_PATH')
    if stats_database:
        try:
            from apiServer.sync_stats import StatsStore
        except ImportError:
            from sync_stats import StatsStore
        stats_store = StatsStore(stats_database)
    app = make_app(config, store=store, stats_store=stats_store)
    app.listen(server['port'], address=server['host'], max_body_size=65536)
    logging.info("OAuth service listening on %s:%s", config["server"]["host"], config["server"]["port"])
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__": main()
