import json
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import tornado.testing

from apiServer import app as auth_app
from apiServer.app import OAuthClient, SessionStore, load_config, make_app


class FakeOAuth:
    config = {"client_id": "public-client"}

    def create_qr_session(self):
        return {"sid": "fake-sid", "authorization_url": "https://example.invalid/qr"}

    def authorization_url(self, state):
        return "https://example.invalid/auth?state=" + state

    def exchange_code(self, code):
        return {"access_token": "access", "refresh_token": "refresh", "refresh_proof": "c" * 64, "expires_in": 3600}

    def refresh(self, token, proof):
        if proof != "c" * 64:
            raise PermissionError("invalid refresh proof")
        return {"access_token": "next", "refresh_token": token, "refresh_proof": proof}

    def qr_status(self, sid):
        return {"status": "LoginSuccess", "auth_code": "fake-code"}


class OAuthTests(unittest.TestCase):
    def test_refresh_proof_is_checked_and_redirects_disabled(self):
        config = {"client_id": "id", "client_secret": "secret", "signing_secret": "s" * 32,
                  "token_url": "https://provider.invalid/token", "callback_url": "https://auth.invalid/cb"}
        response = mock.Mock(status_code=200)
        response.json.return_value = {"access_token": "a", "refresh_token": "r"}
        session = mock.Mock(); session.request.return_value = response
        client = OAuthClient(config, session)
        result = client.refresh("r", client._proof("r"))
        self.assertEqual("r", result["refresh_token"])
        self.assertFalse(session.request.call_args.kwargs["allow_redirects"])
        with self.assertRaises(PermissionError): client.refresh("r", "0" * 64)
        self.assertEqual(1, session.request.call_count)

    def test_config_requires_credentials_and_signing_secret(self):
        with self.assertRaises(ValueError): load_config({"AUTH_PUBLIC_BASE_URL": "http://localhost"})


class SessionStoreTests(unittest.TestCase):
    def test_state_holder_expiry_and_concurrent_single_claim(self):
        now = [10.0]
        store = SessionStore(ttl=60, clock=lambda: now[0])
        session = store.create("127.0.0.1")
        with self.assertRaises(KeyError): store.begin_callback(session.state)
        store.enable_callback(session)
        with self.assertRaises(KeyError): store.begin_callback('wrong-state')
        self.assertIs(session, store.begin_callback(session.state))
        store.complete(session, {'access_token': 'fixture'})
        outcomes = []
        def claim():
            try: outcomes.append(store.claim(session.session_id, session.poll_token))
            except KeyError: outcomes.append(None)
        threads = [threading.Thread(target=claim) for _ in range(8)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(1, sum(value is not None for value in outcomes))
        with self.assertRaises(KeyError): store.get(session.session_id)
        expired = store.create("127.0.0.1"); now[0] = 71
        with self.assertRaises(KeyError): store.get(expired.session_id)

    def test_active_session_limit_is_bounded(self):
        store = SessionStore(max_sessions_per_ip=10, max_sessions=1)
        store.create("first-ip")
        with self.assertRaises(RuntimeError): store.create("second-ip")


class Endpoints(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        self.store = SessionStore()
        return make_app({"server": {"ttl": 300, "max_sessions": 10}}, oauth=FakeOAuth(), store=self.store)

    def test_real_local_tornado_flow_and_no_store(self):
        with mock.patch.object(auth_app, '_qr_data_url', return_value='data:image/png;base64,ZmFrZQ=='), \
                mock.patch.object(FakeOAuth, 'create_qr_session', side_effect=OSError('use callback')):
            response = self.fetch("/v1/aliyun/sessions", method="POST", body="{}")
        self.assertEqual(201, response.code)
        self.assertEqual("no-store", response.headers["Cache-Control"])
        data = json.loads(response.body)
        self.assertTrue(data["qr_code"].startswith("data:image/png;base64,"))
        url = self.fetch("/v1/aliyun/callback?state=invalid&code=fake").code
        self.assertEqual(400, url)
        state = parse_qs(urlparse(data['authorization_url']).query)['state'][0]
        callback_path = '/v1/aliyun/callback?state={}&code=fake'.format(state)
        with self.assertLogs(auth_app.__name__, level='INFO') as log:
            self.assertEqual(200, self.fetch(callback_path).code)
            self.assertEqual(400, self.fetch(callback_path).code)
        self.assertFalse(any(state in line or 'code=fake' in line for line in log.output))
        denied = self.fetch("/v1/aliyun/sessions/" + data["session_id"], headers={"X-Authorization-Session": "wrong-holder"})
        self.assertEqual(403, denied.code)
        headers = {"X-Authorization-Session": data["poll_token"]}
        status = self.fetch("/v1/aliyun/sessions/" + data["session_id"], headers=headers)
        self.assertEqual("authorized", json.loads(status.body)["status"])
        claim = self.fetch("/v1/aliyun/sessions/{}/claim".format(data["session_id"]), method="POST", body="{}", headers=headers)
        self.assertEqual(200, claim.code)
        self.assertEqual("access", json.loads(claim.body)["access_token"])
        second = self.fetch("/v1/aliyun/sessions/{}/claim".format(data["session_id"]), method="POST", body="{}", headers=headers)
        self.assertEqual(404, second.code)

    def test_callback_exchange_failure_does_not_log_query_or_provider_error(self):
        item = self.store.create('fixture')
        self.store.enable_callback(item)
        marker = 'synthetic-provider-detail'
        with mock.patch.object(FakeOAuth, 'exchange_code', side_effect=RuntimeError(marker)), self.assertLogs(level='INFO') as log:
            response = self.fetch('/v1/aliyun/callback?code=synthetic-code&state=' + item.state)
        self.assertEqual(502, response.code)
        for value in (item.state, 'synthetic-code', marker):
            self.assertFalse(any(value in line for line in log.output))
            self.assertNotIn(value.encode(), response.body)

    def test_qr_poll_drives_authorization_and_refresh_is_holder_scoped(self):
        with mock.patch.object(auth_app, '_qr_data_url', return_value='data:image/png;base64,ZmFrZQ=='):
            session = json.loads(self.fetch('/v1/aliyun/sessions', method='POST', body='{}').body)
        url = '/v1/aliyun/sessions/' + session['session_id']
        headers = {'X-Authorization-Session': session['poll_token']}
        self.assertEqual('qrcode', session['mode'])
        self.assertEqual('authorized', json.loads(self.fetch(url, headers=headers).body)['status'])
        grant = json.loads(self.fetch(url + '/claim', method='POST', body='{}', headers=headers).body)
        response = self.fetch('/v1/aliyun/token/refresh', method='POST', body=json.dumps({
            k: grant[k] for k in ('refresh_token', 'refresh_proof')}))
        self.assertEqual('next', json.loads(response.body)['access_token'])

    @tornado.testing.gen_test
    async def test_application_qr_client_can_consume_this_service(self):
        from service.storage import aliyunAuth, storageService
        self.addCleanup(aliyunAuth._sessions.clear)
        with mock.patch.object(storageService, '_requireTaoSync'), \
                mock.patch.object(aliyunAuth, '_auth_server_url', return_value=self.get_url('/').rstrip('/')), \
                mock.patch.object(auth_app, '_qr_data_url', return_value='data:image/png;base64,ZmFrZQ=='):
            session = await self.io_loop.run_in_executor(None, aliyunAuth.start, 12)
            self.assertNotIn('poll_token', session)
            result = await self.io_loop.run_in_executor(None, aliyunAuth.poll, 12, session['handle'])
            self.assertEqual(('authorized', 'refresh'), (result['status'], result['config']['refresh_token']))
            with self.assertRaises(ValueError):
                await self.io_loop.run_in_executor(None, aliyunAuth.poll, 12, session['handle'])


if __name__ == "__main__":
    unittest.main()
