import hmac
import json
import logging

from tornado.web import RequestHandler

from common import commonService, commonUtils
from common.LNG import G, set_context_lang
from common.config import getConfig
from service.system import apiKey, userService

cookieName = 'openlist_sync'


def publicUser(user):
    return {field: user[field] for field in ('id', 'userName', 'createTime') if field in user}


def buildSessionCookie(user):
    return json.dumps({'id': user['id'], 'userName': user['userName'],
                       'sv': commonUtils.sessionVersion(user)})


def resolveSessionUser(cookie):
    if (not isinstance(cookie, dict) or set(cookie) != {'id', 'userName', 'sv'}
            or type(cookie['id']) is not int or not isinstance(cookie['sv'], str)
            or not cookie['sv'].isascii()):
        return None
    try:
        user = userService.getUser(cookie['id'])
    except Exception:
        return None
    if (user['userName'] == cookie['userName']
            and hmac.compare_digest(cookie['sv'], commonUtils.sessionVersion(user))):
        return user
    return None


class BaseHandler(RequestHandler):
    @property
    def session_cookie_name(self):
        return '__Host-openlist_sync' if self.request.protocol == 'https' else cookieName

    def get_current_user(self):
        raw = self.get_signed_cookie(self.session_cookie_name, max_age_days=getConfig()['server']['expires'])
        try:
            return resolveSessionUser(json.loads(raw)) if raw else None
        except (TypeError, ValueError):
            return None

    def set_session_cookie(self, user):
        self.set_signed_cookie(self.session_cookie_name, buildSessionCookie(user),
                               expires_days=getConfig()['server']['expires'], httponly=True,
                               samesite='Lax', secure=self.request.protocol == 'https')

    def allows_execution_key(self, req):
        return False

    def auth_error(self, key, code, http_status=None):
        if http_status is not None:
            self.set_status(http_status)
        self.set_header('Content-Type', 'application/json; charset=UTF-8')
        self.write(commonService.result_map(G(key), code))


def handle_request(func):
    def wrapper(self):
        lang = set_context_lang(self.request.headers.get('Accept-Language'))
        try:
            user = None
            key = self.request.headers.get('Authorization')
            if key is not None:
                execution = key.startswith('tx-')
                user = apiKey.resolveUser(key, 'execute' if execution else 'general')
                if user is None:
                    return self.auth_error('api_key_invalid', 401, 401)
            elif self.request.path != '/svr/noAuth/login':
                user = self.current_user
                if user is None:
                    expired = self.get_cookie(self.session_cookie_name) is not None
                    self.clear_cookie(self.session_cookie_name, secure=self.request.protocol == 'https')
                    return self.auth_error('login_expired' if expired else 'sign_in', 401)
            req = commonService.get_post_data(self)
            if key is not None and execution and not self.allows_execution_key(req):
                return self.auth_error('api_key_invalid', 401, 401)
            req['__lang'] = lang
            if user is not None:
                req['__user'] = publicUser(user)
            msg = commonService.result_map(func(self, req))
        except Exception as e:
            msg = commonService.result_map(str(e), 500)
            logging.getLogger().exception(e)
        self.set_header('Content-Type', 'application/json; charset=UTF-8')
        self.write(msg)
    return wrapper
