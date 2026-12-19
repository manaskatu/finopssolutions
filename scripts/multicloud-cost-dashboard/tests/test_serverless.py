"""Serverless deployment tests: Lambda handler, Cognito session auth, storage, async remediation.

Runs offline. Auth is exercised with a locally generated RSA key standing in for
the Cognito JWKS; AWS calls are stubbed.
"""
import base64
import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

POOL, CLIENT, REGION, SECRET = 'us-east-1_TESTPOOL', 'testclient123', 'us-east-1', 'x' * 40
ISS = f'https://cognito-idp.{REGION}.amazonaws.com/{POOL}'


def _event(method, path, query='', cookies=None, headers=None, body=None):
    h = {'host': 'abc.lambda-url.us-east-1.on.aws', 'x-origin-verify': SECRET, 'x-forwarded-for': '203.0.113.7, 130.176.0.1'}
    h.update({k.lower(): v for k, v in (headers or {}).items()})
    ev = {'version': '2.0', 'routeKey': '$default', 'rawPath': path, 'rawQueryString': query,
          'headers': h, 'requestContext': {'http': {'method': method, 'path': path, 'sourceIp': '130.176.0.1',
                                                    'protocol': 'HTTP/1.1', 'userAgent': 'test'},
                                           'domainName': h['host'], 'stage': '$default'},
          'isBase64Encoded': False}
    if cookies:
        ev['cookies'] = [f'{k}={v}' for k, v in cookies.items()]
    if body is not None:
        ev['body'] = json.dumps(body)
        ev['headers']['content-type'] = 'application/json'
    return ev


class ServerlessAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import rsa
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.tmp = tempfile.mkdtemp()
        env = {'AUTH_MODE': 'cognito', 'USER_POOL_ID': POOL, 'USER_POOL_CLIENT_ID': CLIENT,
               'COGNITO_REGION': REGION, 'ORIGIN_SECRET': SECRET, 'LOGIN_TABLE': 'history',
               'ALLOWED_ORIGINS': 'https://new.example.org', 'STORAGE': 'local'}
        cls.env = mock.patch.dict(os.environ, env)
        cls.env.start()
        for m in ('auth', 'storage', 'app', 'lambda_handler'):
            sys.modules.pop(m, None)
        import auth
        import app as app_module
        import lambda_handler
        cls.auth, cls.app_module, cls.lh = auth, app_module, lambda_handler
        app_module.DATA_DIR = cls.tmp
        pub = cls.key.public_key()

        class _Key:
            key = pub
        cls.jwks = mock.patch.object(auth, '_jwks_client', return_value=mock.Mock(get_signing_key_from_jwt=lambda t: _Key))
        cls.jwks.start()
        cls.ddb_rows = []
        auth._ddb = mock.Mock(put_item=lambda **kw: cls.ddb_rows.append(kw['Item']))
        # A fully-shaped snapshot: the collector's own zeroed structure (every key the templates read).
        from datetime import datetime
        from azure_collector import AzureCostCollector
        c = AzureCostCollector()
        now = datetime.utcnow()
        snap = c._empty_snapshot('us-east-1', now, *c._month_bounds(now))
        snap.pop('provider', None)
        snap['cost_by_service'] = [{'service': 'Amazon EC2', 'cost': 1.23}]   # MTD tile = sum of services
        json.dump(snap, open(os.path.join(cls.tmp, 'cost_snapshot_us-east-1.json'), 'w'), default=str)

    @classmethod
    def tearDownClass(cls):
        cls.jwks.stop()
        cls.env.stop()
        for m in ('auth', 'storage', 'app', 'lambda_handler'):
            sys.modules.pop(m, None)

    def token(self, **over):
        import jwt
        now = int(time.time())
        claims = {'sub': 'user-1', 'email': 'a@example.org', 'aud': CLIENT, 'iss': ISS, 'token_use': 'id',
                  'iat': now, 'exp': now + 3600}
        claims.update(over)
        return jwt.encode(claims, self.key, algorithm='RS256')

    def call(self, *a, **kw):
        return self.lh.handler(_event(*a, **kw), None)

    def test_origin_secret_required(self):
        r = self.lh.handler(_event('GET', '/health', headers={'x-origin-verify': 'wrong'}), None)
        self.assertEqual(r['statusCode'], 403)
        self.assertEqual(self.call('GET', '/health')['statusCode'], 200)

    def test_unauthenticated_page_redirects_to_login(self):
        r = self.call('GET', '/optimization', 'region=us-east-1&provider=aws')
        self.assertEqual(r['statusCode'], 302)
        self.assertIn('/login?next=%2Foptimization%3Fregion%3Dus-east-1%26provider%3Daws', r['headers']['location'])

    def test_unauthenticated_api_returns_401(self):
        r = self.call('POST', '/api/refresh', body={'provider': 'aws'})
        self.assertEqual(r['statusCode'], 401)
        self.assertIn('Session expired', r['body'])

    def test_login_page_public_and_configured(self):
        r = self.call('GET', '/login', 'next=/tagging')
        self.assertEqual(r['statusCode'], 200)
        self.assertIn('"clientId": "testclient123"', r['body'])
        self.assertIn('/static/login.js', r['body'])

    def test_open_redirect_blocked(self):
        r = self.call('GET', '/login', 'next=//evil.example.com')
        self.assertIn('"next": "/"', r['body'])

    def test_session_sets_httponly_cookies_and_logs(self):
        self.ddb_rows.clear()
        r = self.call('POST', '/auth/session', body={'idToken': self.token(), 'refreshToken': 'rt-1', 'next': '/governance'},
                      headers={'origin': 'https://new.example.org', 'user-agent': 'UA/1'})
        self.assertEqual(r['statusCode'], 200)
        cookies = r.get('cookies') or r['multiValueHeaders'].get('set-cookie', [])
        joined = ' | '.join(cookies)
        self.assertIn('cmc_id=', joined)
        self.assertIn('cmc_rt=rt-1', joined)
        for flag in ('HttpOnly', 'Secure', 'SameSite=Lax'):
            self.assertIn(flag, joined)
        self.assertEqual(json.loads(r['body'])['next'], '/governance')
        self.assertEqual(self.ddb_rows[-1]['event']['S'], 'SESSION_START')
        self.assertEqual(self.ddb_rows[-1]['ip']['S'], '203.0.113.7')

    def test_bad_tokens_rejected(self):
        for bad in (self.token(aud='other'), self.token(iss='https://evil'), self.token(token_use='access'),
                    self.token(exp=int(time.time()) - 600), 'garbage'):
            r = self.call('POST', '/auth/session', body={'idToken': bad})
            self.assertEqual(r['statusCode'], 401, bad[:20])

    def test_authenticated_page_renders_with_sign_out(self):
        r = self.call('GET', '/', 'region=us-east-1&provider=aws', cookies={'cmc_id': self.token()})
        self.assertEqual(r['statusCode'], 200)
        self.assertIn('Sign out (a@example.org)', r['body'])
        self.assertIn('1.23', r['body'])

    def test_cross_origin_post_rejected(self):
        r = self.call('POST', '/api/refresh', body={}, cookies={'cmc_id': self.token()},
                      headers={'origin': 'https://evil.example.com'})
        self.assertEqual(r['statusCode'], 403)

    def test_expired_token_refreshed_server_side(self):
        fresh = self.token()
        with mock.patch.object(self.auth, '_refresh', return_value=fresh) as ref:
            r = self.call('GET', '/governance', 'region=us-east-1&provider=aws',
                          cookies={'cmc_id': self.token(exp=int(time.time()) - 600), 'cmc_rt': 'rt-1'})
        ref.assert_called_once_with('rt-1')
        self.assertEqual(r['statusCode'], 200)
        cookies = ' | '.join(r.get('cookies') or [])
        self.assertIn('cmc_id=' + fresh, cookies)

    def test_logout_clears_and_records(self):
        self.ddb_rows.clear()
        self.auth._cognito = mock.Mock()
        r = self.call('POST', '/auth/logout', cookies={'cmc_id': self.token(), 'cmc_rt': 'rt-1'},
                      headers={'origin': 'https://new.example.org'})
        self.assertEqual(r['statusCode'], 302)
        self.auth._cognito.revoke_token.assert_called_once_with(Token='rt-1', ClientId=CLIENT)
        self.assertIn('cmc_id=;', ' | '.join(r.get('cookies') or []))
        self.assertEqual(self.ddb_rows[-1]['event']['S'], 'SIGN_OUT')

    def test_static_public(self):
        r = self.call('GET', '/static/login.js')
        self.assertEqual(r['statusCode'], 200)

    def test_background_task_event(self):
        with mock.patch('remediation_engine.run_generation_task') as run:
            out = self.lh.handler({'task': 'remediation_generate', 'region': 'us-east-1'}, None)
        run.assert_called_once()
        self.assertEqual(out['status'], 'done')


class StorageS3Test(unittest.TestCase):
    """S3/DynamoDB backend with stubbed clients."""

    def setUp(self):
        sys.modules.pop('storage', None)
        with mock.patch.dict(os.environ, {'STORAGE': 's3', 'DATA_BUCKET': 'b', 'LOCK_TABLE': 'locks'}):
            import storage
        self.storage = storage
        self.objects, self.locks = {}, {}
        from botocore.exceptions import ClientError

        def get_object(Bucket, Key):
            if Key not in self.objects:
                raise ClientError({'Error': {'Code': 'NoSuchKey', 'Message': 'x'}}, 'GetObject')
            return {'Body': mock.Mock(read=lambda: self.objects[Key])}

        def put_object(Bucket, Key, Body, ContentType):
            self.objects[Key] = Body

        def put_item(TableName, Item, ConditionExpression, ExpressionAttributeValues):
            cur = self.locks.get(Item['lockId']['S'])
            if cur and int(cur['expiresAt']['N']) >= int(ExpressionAttributeValues[':now']['N']):
                raise ClientError({'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}, 'PutItem')
            self.locks[Item['lockId']['S']] = Item

        storage._s3 = mock.Mock(get_object=get_object, put_object=put_object)
        storage._ddb = mock.Mock(put_item=put_item,
                                 get_item=lambda TableName, Key, ConsistentRead: {'Item': self.locks.get(Key['lockId']['S'])} if Key['lockId']['S'] in self.locks else {},
                                 delete_item=lambda TableName, Key: self.locks.pop(Key['lockId']['S'], None))

    def tearDown(self):
        sys.modules.pop('storage', None)

    def test_json_roundtrip_and_missing(self):
        self.assertIsNone(self.storage.read_json('/x', 'a.json'))
        self.storage.write_json('/x', 'a.json', {'k': 1})
        self.assertIn('data/a.json', self.objects)
        self.assertEqual(self.storage.read_json('/x', 'a.json'), {'k': 1})

    def test_lock_exclusive_release_and_stale(self):
        self.assertTrue(self.storage.acquire_lock('/x', 'r.lock', 900))
        self.assertFalse(self.storage.acquire_lock('/x', 'r.lock', 900))
        self.assertTrue(self.storage.lock_exists('/x', 'r.lock'))
        self.storage.release_lock('/x', 'r.lock')
        self.assertFalse(self.storage.lock_exists('/x', 'r.lock'))
        self.locks['s.lock'] = {'lockId': {'S': 's.lock'}, 'expiresAt': {'N': str(int(time.time()) - 5)}}
        self.assertTrue(self.storage.acquire_lock('/x', 's.lock', 900))   # stale lock taken over


class RemediationAsyncTest(unittest.TestCase):
    def test_start_generation_invokes_lambda_async_in_s3_mode(self):
        import remediation_engine as re_
        with mock.patch.object(re_.storage, 'is_s3', return_value=True), \
                mock.patch.object(re_.storage, 'read_json', return_value={}), \
                mock.patch.object(re_.storage, 'write_json'), \
                mock.patch.object(re_.storage, 'acquire_lock', return_value=True), \
                mock.patch.dict(os.environ, {'AWS_LAMBDA_FUNCTION_NAME': 'fn'}), \
                mock.patch('boto3.client') as client:
            ok, reason = re_.start_generation('us-west-2', '/x', force=False, only_keys=['k1'])
        self.assertTrue(ok, reason)
        kw = client.return_value.invoke.call_args.kwargs
        self.assertEqual(kw['InvocationType'], 'Event')
        self.assertEqual(json.loads(kw['Payload']), {'task': 'remediation_generate', 'region': 'us-west-2',
                                                     'force': False, 'keys': ['k1']})


if __name__ == '__main__':
    unittest.main()
