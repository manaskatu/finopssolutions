"""Cognito sign-in for the serverless deployment (same login logic as Cost Continuum).

Flow
  1. /login (static page + static/login.js) talks to Cognito directly from the
     browser: SignUp -> ConfirmSignUp (emailed code, Resend code) -> InitiateAuth
     with USER_PASSWORD_AUTH. Identical to the Cost Continuum login page.
  2. The browser POSTs the returned ID and refresh tokens to /auth/session. The
     server verifies the ID token (RS256 signature against the pool JWKS, issuer,
     audience, token_use, expiry) and stores both tokens in Secure, HttpOnly,
     SameSite=Lax cookies, so ordinary page navigations are authenticated.
  3. Every request is checked. An expired ID token is refreshed server-side with
     REFRESH_TOKEN_AUTH (refresh token valid REFRESH_TOKEN_DAYS, as in Cost
     Continuum). No valid session -> pages redirect to /login, /api/* returns 401.
  4. Sign out revokes the refresh token and clears the cookies.

Login history (DynamoDB $LOGIN_TABLE): the Cognito Post Authentication trigger
records every successful sign-in (SIGN_IN); this module adds SESSION_START (with
source IP and user agent) and SIGN_OUT.

Disabled unless AUTH_MODE=cognito, so the EC2 deployment and the unit tests are
unchanged. Optional ORIGIN_SECRET: requests must carry the X-Origin-Verify header
that CloudFront adds, so the Lambda function URL cannot be used to bypass
CloudFront and AWS WAF.
"""
import hmac
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote

from flask import g, jsonify, make_response, redirect, render_template, request

log = logging.getLogger('auth')

ENABLED = os.environ.get('AUTH_MODE', '').lower() == 'cognito'
REGION = os.environ.get('COGNITO_REGION') or os.environ.get('AWS_REGION', 'us-east-1')
POOL_ID = os.environ.get('USER_POOL_ID', '')
CLIENT_ID = os.environ.get('USER_POOL_CLIENT_ID', '')
LOGIN_TABLE = os.environ.get('LOGIN_TABLE', '')
ORIGIN_SECRET = os.environ.get('ORIGIN_SECRET', '')
ALLOWED_ORIGINS = {o.strip().rstrip('/') for o in os.environ.get('ALLOWED_ORIGINS', '').split(',') if o.strip()}
REFRESH_TOKEN_DAYS = int(os.environ.get('REFRESH_TOKEN_DAYS', '1'))

ID_COOKIE, RT_COOKIE = 'cmc_id', 'cmc_rt'
PUBLIC_PATHS = ('/login', '/auth/session', '/auth/logout', '/health', '/favicon.ico')
PUBLIC_PREFIXES = ('/static/',)

_jwks = None
_cognito = None
_ddb = None


# --------------------------------------------------------------------- helpers
def _issuer():
    return f'https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}'


def _jwks_client():
    global _jwks
    if _jwks is None:
        import jwt
        _jwks = jwt.PyJWKClient(_issuer() + '/.well-known/jwks.json', cache_keys=True, lifespan=3600)
    return _jwks


def verify_id_token(token):
    """Return the claims of a valid ID token for this pool/client, else None."""
    if not token:
        return None
    import jwt
    try:
        key = _jwks_client().get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=['RS256'], audience=CLIENT_ID, issuer=_issuer(),
                            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub']}, leeway=30)
    except Exception as e:  # expired, bad signature, wrong pool, malformed
        log.info('id token rejected: %s', type(e).__name__)
        return None
    if claims.get('token_use') != 'id':
        return None
    return claims


def _cognito_client():
    global _cognito
    if _cognito is None:
        import boto3
        _cognito = boto3.client('cognito-idp', region_name=REGION)
    return _cognito


def _refresh(refresh_token):
    try:
        r = _cognito_client().initiate_auth(AuthFlow='REFRESH_TOKEN_AUTH', ClientId=CLIENT_ID,
                                            AuthParameters={'REFRESH_TOKEN': refresh_token})
        return r['AuthenticationResult']['IdToken']
    except Exception as e:
        log.info('refresh failed: %s', type(e).__name__)
        return None


def _client_ip():
    viewer = request.headers.get('CloudFront-Viewer-Address', '')
    if viewer:
        return viewer.rsplit(':', 1)[0].strip('[]')
    fwd = request.headers.get('X-Forwarded-For', '')
    return fwd.split(',')[0].strip() if fwd else (request.remote_addr or '')


def record_event(claims, event, **extra):
    """Append one login-history row. Never blocks sign-in on a write failure."""
    if not LOGIN_TABLE or not claims:
        return
    global _ddb
    try:
        if _ddb is None:
            import boto3
            _ddb = boto3.client('dynamodb')
        now = datetime.now(timezone.utc)
        item = {'userId': {'S': claims['sub']},
                'eventTime': {'S': now.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z#' + event},
                'event': {'S': event}, 'email': {'S': claims.get('email', '')},
                'day': {'S': now.strftime('%Y-%m-%d')}, 'source': {'S': 'dashboard'}}
        for k, v in extra.items():
            if v:
                item[k] = {'S': str(v)[:512]}
        _ddb.put_item(TableName=LOGIN_TABLE, Item=item)
    except Exception as e:
        log.warning('login history write failed: %s', e)


def _set_session_cookies(resp, id_token, claims, refresh_token=None):
    max_age = max(60, int(claims['exp'] - time.time()))
    resp.set_cookie(ID_COOKIE, id_token, max_age=max_age, secure=True, httponly=True, samesite='Lax', path='/')
    if refresh_token:
        resp.set_cookie(RT_COOKIE, refresh_token, max_age=REFRESH_TOKEN_DAYS * 86400, secure=True,
                        httponly=True, samesite='Lax', path='/')
    return resp


def _clear_session_cookies(resp):
    for name in (ID_COOKIE, RT_COOKIE):
        resp.delete_cookie(name, path='/', secure=True, httponly=True, samesite='Lax')
    return resp


def _safe_next(value):
    """Only same-site relative paths, so /login cannot be used as an open redirect."""
    value = value or '/'
    if not value.startswith('/') or value.startswith('//') or '\\' in value:
        return '/'
    return value


def _origin_ok():
    origin = (request.headers.get('Origin') or '').rstrip('/')
    return not origin or not ALLOWED_ORIGINS or origin in ALLOWED_ORIGINS


# ------------------------------------------------------------------- wiring
def init_app(app):
    @app.context_processor
    def _auth_context():
        return {'auth_user': getattr(g, 'auth_user', None), 'auth_enabled': ENABLED}

    if not ENABLED:
        return

    @app.before_request
    def _require_session():
        if ORIGIN_SECRET and not hmac.compare_digest(request.headers.get('X-Origin-Verify', ''), ORIGIN_SECRET):
            return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and not _origin_ok():
            return jsonify({'status': 'error', 'message': 'Cross-origin request rejected'}), 403
        path = request.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return None
        claims = verify_id_token(request.cookies.get(ID_COOKIE))
        if not claims and request.cookies.get(RT_COOKIE):
            new_id = _refresh(request.cookies.get(RT_COOKIE))
            claims = verify_id_token(new_id)
            if claims:
                g.refreshed_id_token = (new_id, claims)
        if not claims:
            if path.startswith('/api/'):
                return jsonify({'status': 'error', 'message': 'Session expired. Please sign in.',
                                'login': '/login'}), 401
            target = request.full_path if request.query_string else path
            resp = make_response(redirect('/login?next=' + quote(target, safe='')))
            return _clear_session_cookies(resp)
        g.auth_user = {'email': claims.get('email', ''), 'sub': claims['sub']}
        return None

    @app.after_request
    def _apply_refresh(resp):
        refreshed = getattr(g, 'refreshed_id_token', None)
        if refreshed:
            _set_session_cookies(resp, refreshed[0], refreshed[1])
        resp.headers.setdefault('Cache-Control', 'no-store')
        return resp

    @app.route('/login')
    def login_page():
        return render_template('login.html', cognito_region=REGION, client_id=CLIENT_ID,
                               next_url=_safe_next(request.args.get('next')))

    @app.route('/auth/session', methods=['POST'])
    def create_session():
        body = request.get_json(silent=True) or {}
        claims = verify_id_token(body.get('idToken'))
        if not claims:
            return jsonify({'status': 'error', 'message': 'Sign-in could not be verified.'}), 401
        record_event(claims, 'SESSION_START', ip=_client_ip(), userAgent=request.headers.get('User-Agent', ''))
        resp = jsonify({'status': 'ok', 'next': _safe_next(body.get('next'))})
        return _set_session_cookies(resp, body['idToken'], claims, body.get('refreshToken'))

    @app.route('/auth/logout', methods=['POST'])
    def logout():
        claims = verify_id_token(request.cookies.get(ID_COOKIE))
        rt = request.cookies.get(RT_COOKIE)
        if rt:
            try:
                _cognito_client().revoke_token(Token=rt, ClientId=CLIENT_ID)
            except Exception as e:
                log.info('revoke failed: %s', type(e).__name__)
        record_event(claims, 'SIGN_OUT', ip=_client_ip())
        return _clear_session_cookies(make_response(redirect('/login')))
