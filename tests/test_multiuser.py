"""Security and real HTTP regressions for individual-user access."""
import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.datastructures import Headers
from starlette.testclient import TestClient

from cadbridge.config import Settings
from cadbridge.connect import callback_code, pkce
from cadbridge.connections import Connection, ConnectionStore
from cadbridge.errors import ConfigError, UpstreamError
from cadbridge.identity import OAuthAuthenticator, principal_id
from cadbridge.providers.local import LocalProvider
from cadbridge.samples import build_simple
from cadbridge.server import create_app

ISSUER = 'https://identity.example.test/'
AUDIENCE = 'https://cad.example.test/mcp'
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(subject='alice', **overrides):
    claims = dict(iss=ISSUER, aud=AUDIENCE, sub=subject, iat=int(time.time()),
                  exp=int(time.time())+300, scope='cadbridge:read')
    claims.update(overrides)
    return jwt.encode(claims, KEY, algorithm='RS256', headers={'kid': 'test'})


def verifier():
    auth = OAuthAuthenticator(issuer=ISSUER, audience=AUDIENCE, jwks_url=ISSUER+'jwks', scope='cadbridge:read')
    auth.keys.get_signing_key_from_jwt = lambda _: SimpleNamespace(key=KEY.public_key())
    return auth


@pytest.mark.anyio
async def test_verified_identity_and_scope():
    auth = verifier()
    principal = await auth.authenticate(Headers({'authorization': 'Bearer '+token()}))
    assert principal.id == principal_id(ISSUER, 'alice')
    assert principal.id != principal_id('https://other.example/', 'alice')
    for invalid in [token(aud='https://graph.microsoft.com'), token(iss='https://attacker.example/'),
                    token(exp=1), token(scope=''), token(sub=''), token(iat=int(time.time())+600),
                    token()[:-10]+'xxxxxxxxxx', 'not-a-token']:
        assert await auth.authenticate(Headers({'authorization': 'Bearer '+invalid})) is None


def connection(root='root'):
    return Connection(provider='gdrive', client_id='client', root=root, refresh_token='secret-refresh')


def test_store_encryption_and_identity_binding(tmp_path):
    key = Fernet.generate_key().decode()
    store = ConnectionStore(tmp_path/'connections', key)
    alice, bob = principal_id(ISSUER, 'alice'), principal_id(ISSUER, 'bob')
    store.write(alice, {'gdrive': connection()})
    assert b'secret-refresh' not in store.path(alice).read_bytes()
    assert store.path(alice).stat().st_mode & 0o777 == 0o600
    assert store.read(alice)['gdrive'].refresh_token.get_secret_value() == 'secret-refresh'
    assert store.read(bob) == {}
    store.path(bob).write_bytes(store.path(alice).read_bytes())
    with pytest.raises(ConfigError): store.read(bob)
    with pytest.raises(ConfigError): ConnectionStore(store.directory, Fernet.generate_key().decode()).read(alice)
    with pytest.raises(ConfigError): store.read('../alice')


@pytest.mark.anyio
async def test_refresh_rotation_and_safe_failure(tmp_path):
    store = ConnectionStore(tmp_path, Fernet.generate_key().decode())
    identity = principal_id(ISSUER, 'alice')
    original = connection()
    store.write(identity, {'gdrive': original})
    requests = []
    def handler(request):
        requests.append(request)
        assert str(request.url) == 'https://oauth2.googleapis.com/token'
        return httpx.Response(200, json={'access_token': 'access', 'refresh_token': 'rotated', 'expires_in': 3600})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await store.refresh(identity, 'gdrive', original, client) == ('access', 3600)
        assert store.read(identity)['gdrive'].refresh_token.get_secret_value() == 'rotated'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(400, json={'error': 'secret-refresh'}))) as client:
        with pytest.raises(UpstreamError) as exc:
            await store.refresh(identity, 'gdrive', original, client)
        assert 'secret-refresh' not in str(exc.value)


def test_pkce_and_callback_validation():
    assert pkce('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk') == 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'
    assert callback_code('/callback?state=abc&code=good', 'abc') == 'good'
    for path in ['/callback?state=wrong&code=good', '/callback?state=abc&code=a&code=b',
                 '/other?state=abc&code=good', '/callback?state=abc&code=good&error=denied']:
        assert callback_code(path, 'abc') is None


@pytest.fixture
def multi(tmp_path, monkeypatch):
    roots = {}
    for who in ['alice', 'bob']:
        root = tmp_path/who
        root.mkdir()
        build_simple(root/'same.dxf', label=who.upper()+' PRIVATE')
        roots[who] = root
    build_simple(roots['alice']/'alice-only.dxf', label='ALICE SECRET')
    class ScopedLocal(LocalProvider):
        name = 'gdrive'
        def __init__(self, root_folder_id, **kwargs):
            super().__init__(roots[root_folder_id], max_file_bytes=1000000)
    monkeypatch.setattr('cadbridge.multiuser.GoogleDriveProvider', ScopedLocal)
    settings = Settings(_env_file=None, auth_mode='oauth', oauth_issuer=ISSUER, oauth_audience=AUDIENCE,
                        oauth_jwks_url=ISSUER+'jwks', connections_dir=tmp_path/'connections',
                        connections_encryption_key=Fernet.generate_key().decode(), cache_dir=tmp_path/'cache',
                        local_root=roots['alice'], rate_limit_per_minute=0)
    app = create_app(settings)
    app.state.authenticator.keys.get_signing_key_from_jwt = lambda _: SimpleNamespace(key=KEY.public_key())
    for who in roots:
        app.state.connections.write(principal_id(ISSUER, who), {'gdrive': connection(who)})
    with TestClient(app) as client:
        yield client, settings, app


def rpc(client, who, method, params=None):
    response = client.post('/mcp', headers={'authorization': 'Bearer '+token(who),
                           'accept': 'application/json, text/event-stream',
                           'x-cadbridge-user': principal_id(ISSUER, 'alice')},
                           json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})
    assert response.status_code == 200, response.text
    if response.headers['content-type'].startswith('text/event-stream'):
        return json.loads([line[5:].strip() for line in response.text.splitlines() if line.startswith('data:')][-1])
    return response.json()


def test_http_user_isolation_and_discovery(multi):
    client, settings, app = multi
    assert client.get('/mcp').status_code == 401
    assert 'resource_metadata=' in client.get('/mcp').headers['www-authenticate']
    metadata = client.get('/.well-known/oauth-protected-resource/mcp').json()
    assert metadata['resource'] == AUDIENCE
    assert metadata['authorization_servers'] == [ISSUER]
    assert client.get('/connections/health').status_code == 401
    for who in ['alice', 'bob']:
        listing = rpc(client, who, 'tools/call', {'name': 'list_drawings', 'arguments': {'recursive': True}})
        assert ('alice-only' in json.dumps(listing)) == (who == 'alice')
    def read(who):
        result = rpc(client, who, 'tools/call', {'name': 'extract_text', 'arguments': {'file_id': 'same.dxf'}})
        serialized = json.dumps(result)
        assert who.upper()+' PRIVATE' in serialized
        assert ('BOB PRIVATE' if who == 'alice' else 'ALICE PRIVATE') not in serialized
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(read, ['alice', 'bob', 'bob', 'alice']))
    denied = rpc(client, 'bob', 'tools/call', {'name': 'extract_text', 'arguments': {'file_id': 'alice-only.dxf'}})
    assert denied['result']['isError'] is True
    assert 'ALICE SECRET' not in json.dumps(denied)
    for who in ['alice', 'bob']:
        assert (settings.cache_dir/principal_id(ISSUER, who)).is_dir()
    # Unknown users do not fall back to the globally configured local folder.
    response = client.get('/connections/health', headers={'authorization': 'Bearer '+token('unknown')})
    assert response.status_code == 409
    assert 'alice' not in response.text
    assert client.get('/connections/health', headers={'authorization': 'Bearer '+token('bob')}).json()['status'] == 'ok'


def test_oauth_config_fails_closed(tmp_path):
    with pytest.raises(ConfigError):
        Settings(_env_file=None, auth_mode='oauth').validate_for_serving()
    with pytest.raises(ConfigError):
        Settings(_env_file=None, auth_mode='oauth', oauth_issuer=ISSUER, oauth_audience=AUDIENCE,
                 oauth_jwks_url=ISSUER+'jwks', connections_dir=tmp_path,
                 connections_encryption_key=Fernet.generate_key().decode(), mcp_stateless=False).validate_for_serving()

@pytest.mark.anyio
async def test_delegated_onedrive_uses_signed_in_user():
    from cadbridge.providers.onedrive import OneDriveProvider
    from cadbridge.providers._http import AccessToken
    async def fetch(client):
        return 'delegated-token', 3600
    def handler(request):
        assert str(request.url).startswith('https://graph.microsoft.com/v1.0/me/drive')
        assert request.headers['authorization'] == 'Bearer delegated-token'
        return httpx.Response(200, json={'id': 'personal-drive'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OneDriveProvider(access_token=AccessToken(fetch), http_client=client, max_file_bytes=1000)
        assert await provider._drive_base() == 'https://graph.microsoft.com/v1.0/drives/personal-drive'


def test_disconnect_prevents_new_requests(multi):
    client, _, app = multi
    alice = principal_id(ISSUER, 'alice')
    rpc(client, 'alice', 'tools/call', {'name': 'get_drawing_summary', 'arguments': {'file_id': 'same.dxf'}})
    app.state.connections.write(alice, {})
    response = client.post('/mcp', headers={'authorization': 'Bearer '+token('alice')}, json={})
    assert response.status_code == 409


def test_portal_login_and_csrf(multi, monkeypatch):
    from urllib.parse import urlsplit, parse_qs
    from cadbridge.account import SESSION, FLOW
    client, settings, app = multi
    settings.oauth_client_id = 'portal-client'
    settings.oauth_authorization_endpoint = ISSUER+'authorize'
    settings.oauth_token_endpoint = ISSUER+'token'
    settings.google_oauth_client_id = 'google-web-client'
    client.base_url = 'https://cad.example.test'
    assert 'Sign in' in client.get('/account').text
    response = client.get('/account/login', follow_redirects=False)
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.headers['location']).query)
    assert query['resource'] == [AUDIENCE]
    assert query['code_challenge_method'] == ['S256']
    assert 'HttpOnly' in response.headers['set-cookie'] and 'Secure' in response.headers['set-cookie']
    assert client.get('/account/callback?state=wrong&code=code').status_code == 400
    async def exchange(url, data):
        assert url == settings.oauth_token_endpoint
        assert pkce(data['code_verifier']) == query['code_challenge'][0]
        return {'access_token': token('alice')}
    monkeypatch.setattr(app.state.portal, 'exchange', exchange)
    response = client.get('/account/callback', params={'state': query['state'][0], 'code': 'valid-code'}, follow_redirects=False)
    assert response.status_code == 303
    session = app.state.portal.unseal(client.cookies.get(SESSION), 'session', 900)
    assert session['identity'] == principal_id(ISSUER, 'alice')
    page = client.get('/account')
    assert 'Connected folder: alice' in page.text and 'bob' not in page.text
    assert 'secret-refresh' not in page.text
    assert client.post('/account/disconnect', data={'provider':'gdrive', 'csrf':session['csrf']}).status_code == 403
    assert client.post('/account/disconnect', headers={'origin':'https://evil.example'}, data={'provider':'gdrive', 'csrf':session['csrf']}).status_code == 403
    assert client.post('/account/disconnect', headers={'origin':'https://cad.example.test'}, data={'provider':'gdrive', 'csrf':'bad'}).status_code == 403
    response = client.post('/account/disconnect', headers={'origin':'https://cad.example.test'}, data={'provider':'gdrive', 'csrf':session['csrf']}, follow_redirects=False)
    assert response.status_code == 303
    assert app.state.connections.read(session['identity']) == {}
    assert app.state.connections.read(principal_id(ISSUER, 'bob'))
    response = client.post('/account/logout', headers={'origin':'https://cad.example.test'}, data={'csrf':session['csrf']}, follow_redirects=False)
    assert response.status_code == 303
    assert 'Sign in' in client.get('/account').text


def test_portal_cloud_link_bound_to_user_and_checks_folder(multi, monkeypatch):
    from cadbridge.account import SESSION, FLOW
    client, settings, app = multi
    settings.oauth_client_id = 'portal'
    settings.google_oauth_client_id = 'google-web'
    client.base_url = 'https://cad.example.test'
    identity = principal_id(ISSUER, 'new-user')
    session = {'kind':'session','identity':identity,'csrf':'csrf'}
    client.cookies.set(SESSION, app.state.portal.seal(session), domain='cad.example.test', path='/')
    response = client.post('/account/connect', headers={'origin':'https://cad.example.test'},
                           data={'provider':'gdrive','root':'new-folder','csrf':'csrf'})
    assert response.status_code == 200 and 'accounts.google.com' in response.text
    flow = app.state.portal.unseal(client.cookies.get(FLOW), 'cloud', 600)
    assert flow['identity'] == identity
    async def exchange(url, data):
        assert url == 'https://oauth2.googleapis.com/token'
        return {'access_token':'upstream-access','refresh_token':'upstream-refresh'}
    monkeypatch.setattr(app.state.portal, 'exchange', exchange)
    checked = []
    class Probe:
        def __init__(self, root_folder_id, **kwargs): checked.append(root_folder_id)
        async def check_access(self): checked.append('verified')
        async def aclose(self): pass
    monkeypatch.setattr('cadbridge.account.GoogleDriveProvider', Probe)
    # Another signed-in person cannot complete the first person's link flow.
    client.cookies.set(SESSION, app.state.portal.seal({**session, 'identity':principal_id(ISSUER,'bob')}), domain='cad.example.test', path='/')
    assert client.get('/account/callback/gdrive', params={'state':flow['state'],'code':'code'}).status_code == 400
    client.cookies.set(SESSION, app.state.portal.seal(session), domain='cad.example.test', path='/')
    response = client.get('/account/callback/gdrive', params={'state':flow['state'],'code':'code'}, follow_redirects=False)
    assert response.status_code == 303
    assert checked == ['new-folder','verified']
    saved = app.state.connections.read(identity)['gdrive']
    assert saved.refresh_token.get_secret_value() == 'upstream-refresh'
    assert b'upstream-refresh' not in app.state.connections.path(identity).read_bytes()
    assert client.get('/account/callback/gdrive', params={'state':flow['state'],'code':'code'}).status_code == 400
