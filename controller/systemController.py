from concurrent.futures import ThreadPoolExecutor

from common.LNG import G, language
from controller.baseController import BaseHandler, handle_request, publicUser
from tornado.concurrent import run_on_executor
from service.system import apiKey, configService, userService


class Login(BaseHandler):
    @handle_request
    def post(self, req):
        user = userService.checkPwd(None, req['passwd'], req['userName'], self.request)
        self.set_session_cookie(user)
        return publicUser(user)

    @handle_request
    def put(self, req):
        return userService.resetPasswd(req['userName'], req['key'], req.get('passwd', None))

    @handle_request
    def delete(self, req):
        self.clear_cookie(self.session_cookie_name, secure=self.request.protocol == 'https')


class User(BaseHandler):
    @handle_request
    def get(self, req):
        return req['__user']

    @handle_request
    def put(self, req):
        user = req['__user']
        if 'userName' in req:
            if set(req) != {'__user', '__lang', 'userName'}:
                raise ValueError(G('invalid_username'))
            renamed = userService.editUserName(user['id'], req['userName'])
            if 'Authorization' not in self.request.headers:
                self.set_session_cookie(renamed)
            return publicUser(renamed)
        userService.editPasswd(user['id'], req['passwd'], req['oldPasswd'], self.request)


class ApiKey(BaseHandler):
    def set_default_headers(self):
        self.set_header('Cache-Control', 'no-store')

    @handle_request
    def get(self, req):
        scope = req.get('scope', 'general')
        if set(req) - {'scope', '__lang', '__user'}:
            raise ValueError(G('api_key_unknown_action'))
        return {'enabled': apiKey.status(scope)}

    @handle_request
    def put(self, req):
        scope = req.get('scope', 'general')
        action = req.get('action')
        if scope not in ('general', 'execute') or action not in ('enable', 'reset', 'disable'):
            raise ValueError(G('api_key_unknown_action'))
        if set(req) - {'scope', 'action', '__lang', '__user'}:
            raise ValueError(G('api_key_unknown_action'))
        return apiKey.change(action, req['__user']['id'], scope)


class Language(BaseHandler):
    @handle_request
    def get(self, req):
        return language()

    @handle_request
    def post(self, req):
        language(req['language'])
        return language()


class Config(BaseHandler):
    @handle_request
    def get(self, req):
        return configService.getConfig()

    @handle_request
    def post(self, req):
        return configService.updateConfig(req)


class ProxyReveal(BaseHandler):
    @handle_request
    def get(self, req):
        self.set_header('Cache-Control', 'no-store')
        return configService.revealProxyServer()


class ProxyTest(BaseHandler):
    executor = ThreadPoolExecutor(2)

    @run_on_executor
    @handle_request
    def post(self, req):
        return configService.testProxyServer(req)
