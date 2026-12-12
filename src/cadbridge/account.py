"""Browser-only OAuth onboarding. Credentials never pass through an MCP client."""
from __future__ import annotations

import html
import json
import secrets
from urllib.parse import urlencode, urlsplit, parse_qs

import httpx
from cryptography.fernet import InvalidToken
from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

from cadbridge.connect import pkce
from cadbridge.connections import Connection, GOOGLE_SCOPE, MICROSOFT_SCOPE
from cadbridge.providers._http import AccessToken
from cadbridge.providers.gdrive import GoogleDriveProvider
from cadbridge.providers.onedrive import OneDriveProvider

SESSION = '__Host-cadbridge-session'
FLOW = '__Host-cadbridge-flow'


class AccountPortal:
    def __init__(self, settings, store, authenticator):
        self.settings, self.store, self.authenticator = settings, store, authenticator
        url = urlsplit(settings.oauth_audience)
        self.origin = f'{url.scheme}://{url.netloc}'

    def seal(self, payload):
        return self.store.cipher.encrypt(json.dumps(payload).encode()).decode()

    def unseal(self, value, kind, ttl):
        try:
            payload = json.loads(self.store.cipher.decrypt((value or '').encode(), ttl=ttl))
            return payload if payload.get('kind') == kind else None
        except (InvalidToken, ValueError, TypeError, AttributeError):
            return None

    def session(self, request):
        return self.unseal(request.cookies.get(SESSION), 'session', 900)

    def cookie(self, response, name, value, max_age):
        response.set_cookie(name, value, max_age=max_age, secure=True, httponly=True, samesite='lax', path='/')

    def page(self, body, status=200):
        return HTMLResponse('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>CADBridge accounts</title><body><main><h1>CADBridge</h1>'+body+'</main></body></html>', status_code=status,
                            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                     'Content-Security-Policy': "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
                                     'X-Content-Type-Options': 'nosniff'})

    async def home(self, request):
        if not self.settings.oauth_client_id:
            return self.page('<p>Browser sign-in is not configured. Ask the administrator to configure the OAuth client and endpoints.</p>', 503)
        session = self.session(request)
        if not session:
            return self.page('<p>Sign in to manage your own drawing folders.</p><a href="/account/login">Sign in</a>')
        try:
            connections = self.store.read(session['identity'])
        except Exception:
            return self.page('<p>Connections are temporarily unavailable.</p>', 503)
        body = '<p>Your cloud credentials stay on this server. Claude can read only the folders you connect.</p>'
        body += '<p>Google consent grants read access to Drive; Microsoft consent grants read access to your files. CADBridge adds its own restriction to the folder you select.</p>'
        csrf = html.escape(session['csrf'], quote=True)
        for provider, title, enabled in [('gdrive', 'Google Drive', self.settings.google_oauth_client_id),
                                          ('onedrive', 'OneDrive', self.settings.microsoft_oauth_client_id)]:
            body += '<h2>'+title+'</h2>'
            if provider in connections:
                body += '<p>Connected folder: '+html.escape(connections[provider].root)+'</p>'
                body += f'<form method="post" action="/account/disconnect"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="provider" value="{provider}"><button>Disconnect {title}</button></form>'
            if enabled:
                label = 'Google Drive folder ID' if provider == 'gdrive' else 'OneDrive folder path, for example /Projects/Drawings'
                body += f'<form method="post" action="/account/connect"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="provider" value="{provider}"><p><label>{label}<br><input required name="root" maxlength="1024"></label></p><button>Connect {title}</button></form>'
            else:
                body += '<p>This provider has not been configured by the administrator.</p>'
        body += f'<form method="post" action="/account/logout"><input type="hidden" name="csrf" value="{csrf}"><button>Sign out</button></form>'
        return self.page(body)

    async def login(self, request):
        s = self.settings
        if not s.oauth_client_id:
            return self.page('<p>Browser sign-in is not configured.</p>', 503)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        query = dict(client_id=s.oauth_client_id, response_type='code', redirect_uri=self.origin+'/account/callback',
                     scope=s.oauth_required_scope, resource=s.oauth_audience, state=state,
                     code_challenge=pkce(verifier), code_challenge_method='S256')
        response = RedirectResponse(s.oauth_authorization_endpoint+'?'+urlencode(query), status_code=303)
        self.cookie(response, FLOW, self.seal(dict(kind='login', state=state, verifier=verifier)), 600)
        return response

    def valid_callback(self, request, kind):
        flow = self.unseal(request.cookies.get(FLOW), kind, 600)
        states = request.query_params.getlist('state')
        codes = request.query_params.getlist('code')
        if (not flow or len(states) != 1 or len(codes) != 1 or not codes[0]
                or not secrets.compare_digest(states[0], flow['state']) or 'error' in request.query_params):
            return None
        return flow

    async def exchange(self, url, data):
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(url, data=data)
        if response.status_code != 200:
            raise ValueError('OAuth exchange failed')
        body = response.json()
        if not isinstance(body.get('access_token'), str) or not body['access_token']:
            raise ValueError('Missing access token')
        return body

    async def login_callback(self, request):
        flow = self.valid_callback(request, 'login')
        if not flow:
            return self.page('<p>Sign-in could not be verified. Start again from the account page.</p>', 400)
        s = self.settings
        data = dict(grant_type='authorization_code', code=request.query_params['code'],
                    redirect_uri=self.origin+'/account/callback', client_id=s.oauth_client_id,
                    code_verifier=flow['verifier'], resource=s.oauth_audience)
        if s.oauth_client_secret:
            data['client_secret'] = s.oauth_client_secret.get_secret_value()
        try:
            body = await self.exchange(s.oauth_token_endpoint, data)
            principal = await self.authenticator.authenticate(Headers({'authorization': 'Bearer '+body['access_token']}))
            if not principal:
                raise ValueError('Invalid resource token')
        except Exception:
            return self.page('<p>Sign-in failed. Check the authorization server configuration and try again.</p>', 400)
        response = RedirectResponse('/account', status_code=303)
        self.cookie(response, SESSION, self.seal(dict(kind='session', identity=principal.id, csrf=secrets.token_urlsafe(32))), 900)
        response.delete_cookie(FLOW, path='/', secure=True, httponly=True, samesite='lax')
        return response

    async def form(self, request):
        session = self.session(request)
        if not session or request.headers.get('origin') != self.origin:
            return None, None
        if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
            return None, None
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                return None, None
        try:
            values = parse_qs(raw.decode(), max_num_fields=8)
        except (ValueError, UnicodeError):
            return None, None
        csrf = values.get('csrf', [])
        if len(csrf) != 1 or not secrets.compare_digest(csrf[0], session['csrf']):
            return None, None
        if any(len(v) != 1 for v in values.values()):
            return None, None
        return session, {k: v[0] for k, v in values.items()}

    async def connect(self, request):
        session, form = await self.form(request)
        if not session:
            return self.page('<p>Session expired or request could not be verified. Sign in and try again.</p>', 403)
        provider, root = form.get('provider'), form.get('root', '').strip()
        s = self.settings
        try:
            if provider == 'gdrive' and s.google_oauth_client_id:
                c = Connection(provider=provider, root=root, refresh_token='pending', client_id=s.google_oauth_client_id)
                endpoint = 'https://accounts.google.com/o/oauth2/v2/auth'
                extra = dict(access_type='offline', prompt='consent', scope=GOOGLE_SCOPE)
            elif provider == 'onedrive' and s.microsoft_oauth_client_id:
                c = Connection(provider=provider, root=root, refresh_token='pending', client_id=s.microsoft_oauth_client_id,
                               tenant=s.microsoft_oauth_tenant)
                endpoint = f'https://login.microsoftonline.com/{c.tenant}/oauth2/v2.0/authorize'
                extra = dict(prompt='select_account', scope=MICROSOFT_SCOPE)
            else:
                raise ValueError('Provider unavailable')
        except Exception:
            return self.page('<p>Choose a configured provider and a valid folder ID or path.</p>', 400)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        query = dict(client_id=c.client_id, response_type='code', redirect_uri=self.origin+'/account/callback/'+provider,
                     state=state, code_challenge=pkce(verifier), code_challenge_method='S256', **extra)
        response = self.page('<p>Continue to your cloud provider to grant read-only access.</p><a href="'+html.escape(endpoint+'?'+urlencode(query), quote=True)+'">Continue to provider sign-in</a>')
        flow = dict(kind='cloud', identity=session['identity'], provider=provider, root=root, state=state, verifier=verifier)
        self.cookie(response, FLOW, self.seal(flow), 600)
        return response

    async def cloud_callback(self, request):
        flow = self.valid_callback(request, 'cloud')
        session = self.session(request)
        provider = request.path_params['provider']
        if not flow or not session or flow['identity'] != session['identity'] or flow['provider'] != provider:
            return self.page('<p>Account authorization could not be verified. Sign in and connect again.</p>', 400)
        s = self.settings
        try:
            c = Connection(provider=provider, root=flow['root'], refresh_token='pending',
                           client_id=s.google_oauth_client_id if provider == 'gdrive' else s.microsoft_oauth_client_id,
                           client_secret=s.google_oauth_client_secret if provider == 'gdrive' else s.microsoft_oauth_client_secret,
                           tenant=s.microsoft_oauth_tenant)
            data = dict(grant_type='authorization_code', code=request.query_params['code'], client_id=c.client_id,
                        redirect_uri=self.origin+'/account/callback/'+provider, code_verifier=flow['verifier'])
            if c.client_secret:
                data['client_secret'] = c.client_secret.get_secret_value()
            body = await self.exchange(c.token_url, data)
            if not isinstance(body.get('refresh_token'), str) or not body['refresh_token']:
                raise ValueError('Offline access was not granted')
            from pydantic import SecretStr
            c.refresh_token = SecretStr(body['refresh_token'])
            async def fetch(client):
                return body['access_token'], 3600
            common = dict(access_token=AccessToken(fetch), max_file_bytes=s.max_file_size_bytes,
                          scan_limit=s.list_scan_limit, timeout=s.http_timeout_seconds)
            source = GoogleDriveProvider(root_folder_id=c.root, **common) if provider == 'gdrive' else OneDriveProvider(root_folder=c.root, **common)
            try:
                import asyncio
                await asyncio.wait_for(source.check_access(), 15)
                if provider == 'onedrive':
                    await asyncio.wait_for(source.list_files(recursive=False), 15)
            finally:
                await source.aclose()
            async with self.store.lock(session['identity']):
                connections = self.store.read(session['identity'])
                connections[provider] = c
                self.store.write(session['identity'], connections)
        except Exception:
            return self.page('<p>Could not connect this folder. Check offline-access consent, folder access, and the app registration, then start again.</p>', 400)
        response = RedirectResponse('/account', status_code=303)
        response.delete_cookie(FLOW, path='/', secure=True, httponly=True, samesite='lax')
        return response

    async def disconnect(self, request):
        session, form = await self.form(request)
        if not session:
            return self.page('<p>Request could not be verified.</p>', 403)
        async with self.store.lock(session['identity']):
            connections = self.store.read(session['identity'])
            connections.pop(form.get('provider'), None)
            self.store.write(session['identity'], connections)
        return RedirectResponse('/account', status_code=303)

    async def logout(self, request):
        session, form = await self.form(request)
        if not session:
            return self.page('<p>Request could not be verified.</p>', 403)
        response = RedirectResponse('/account', status_code=303)
        for name in (SESSION, FLOW):
            response.delete_cookie(name, path='/', secure=True, httponly=True, samesite='lax')
        return response

    def routes(self):
        return [Route('/account', self.home), Route('/account/login', self.login),
                Route('/account/callback', self.login_callback),
                Route('/account/connect', self.connect, methods=['POST']),
                Route('/account/callback/{provider}', self.cloud_callback),
                Route('/account/disconnect', self.disconnect, methods=['POST']),
                Route('/account/logout', self.logout, methods=['POST'])]
