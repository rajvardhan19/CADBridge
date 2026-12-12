"""Administrator-assisted, per-user cloud authorization with browser OAuth + PKCE.

Run on the user's trusted computer with the server's encrypted store mounted securely.
The subject must be the verified `sub` issued by the configured CADBridge identity provider.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from pydantic import SecretStr

from cadbridge.config import Settings
from cadbridge.connections import Connection, ConnectionStore, GOOGLE_SCOPE, MICROSOFT_SCOPE
from cadbridge.errors import ConfigError
from cadbridge.identity import principal_id


def pkce(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')


def callback_code(path: str, state: str) -> str | None:
    parsed = urlsplit(path)
    params = parse_qs(parsed.query)
    received = params.get('state', [])
    codes = params.get('code', [])
    if (parsed.path != '/callback' or len(received) != 1 or len(codes) != 1
            or not hmac.compare_digest(received[0], state) or 'error' in params):
        return None
    return codes[0]


def authorize(connection: Connection, *, timeout: float = 180) -> str:
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    code = None

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *args):
            pass  # URLs contain authorization codes; never log them.

        def do_GET(self):
            nonlocal code
            found = callback_code(self.path, state)
            self.send_response(200 if found else 400)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(b'Authorization received. Return to the terminal.' if found else b'Invalid authorization response. Return to the terminal and retry.')
            if found:
                code = found

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        server.timeout = 1
        redirect = f'http://127.0.0.1:{server.server_port}/callback'
        query = {'client_id': connection.client_id, 'response_type': 'code', 'redirect_uri': redirect,
                 'scope': GOOGLE_SCOPE if connection.provider == 'gdrive' else MICROSOFT_SCOPE,
                 'state': state, 'code_challenge': pkce(verifier), 'code_challenge_method': 'S256'}
        if connection.provider == 'gdrive':
            endpoint = 'https://accounts.google.com/o/oauth2/v2/auth'
            query.update(access_type='offline', prompt='consent')
        else:
            endpoint = f'https://login.microsoftonline.com/{connection.tenant}/oauth2/v2.0/authorize'
            query.update(prompt='select_account')
        url = endpoint + '?' + urlencode(query)
        print('Open this URL in your browser to authorize read-only access:\n' + url, flush=True)
        webbrowser.open(url)
        deadline = time.monotonic() + timeout
        while code is None and time.monotonic() < deadline:
            server.handle_request()
    if code is None:
        raise ConfigError('Authorization timed out. Run the connection command again.')
    data = {'grant_type': 'authorization_code', 'client_id': connection.client_id, 'code': code,
            'redirect_uri': redirect, 'code_verifier': verifier}
    if connection.client_secret:
        data['client_secret'] = connection.client_secret.get_secret_value()
    if connection.provider == 'onedrive':
        data['scope'] = MICROSOFT_SCOPE
    try:
        response = httpx.post(connection.token_url, data=data, timeout=30, follow_redirects=False)
        body = response.json()
        if response.status_code != 200 or not isinstance(body.get('refresh_token'), str) or not body['refresh_token']:
            raise ValueError()
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise ConfigError('Authorization could not be completed. Check the app registration and offline-access consent, then retry.') from None
    return body['refresh_token']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['gdrive', 'onedrive'], required=True)
    parser.add_argument('--subject', required=True, help='Verified CADBridge authorization-server subject; not an email address unless it is the actual sub claim')
    parser.add_argument('--client-id')
    parser.add_argument('--google-client-json', type=Path, help='Google Desktop OAuth client JSON file')
    parser.add_argument('--root', help='Google folder id, or OneDrive folder path')
    parser.add_argument('--drive-id', help='Optional OneDrive drive id; defaults to signed-in user drive')
    parser.add_argument('--tenant', default='common')
    parser.add_argument('--disconnect', action='store_true', help='Remove this user/provider connection from CADBridge')
    args = parser.parse_args()
    try:
        settings = Settings()
        if settings.auth_mode != 'oauth':
            raise ConfigError('Set AUTH_MODE=oauth before connecting individual users.')
        settings.validate_for_serving()
        identity = principal_id(settings.oauth_issuer, args.subject)
        store = ConnectionStore(settings.connections_dir, settings.connections_encryption_key.get_secret_value())
        if args.disconnect:
            connections = store.read(identity)
            connections.pop(args.provider, None)
            store.write(identity, connections)
            print('Connection removed. Revoke consent at the cloud provider to invalidate its refresh token.')
            return
        if not args.root:
            parser.error('--root is required when connecting an account')
        client_id, secret = args.client_id, None
        if args.google_client_json:
            if args.provider != 'gdrive':
                parser.error('--google-client-json is only for gdrive')
            try:
                info = json.loads(args.google_client_json.read_text())['installed']
                client_id, secret = info['client_id'], info.get('client_secret')
            except (OSError, ValueError, KeyError, TypeError):
                raise ConfigError('Use a valid Google Desktop OAuth client JSON file.') from None
        if not client_id:
            parser.error('--client-id or --google-client-json is required')
        connection = Connection(provider=args.provider, client_id=client_id, client_secret=secret,
                                refresh_token='pending', root=args.root, drive_id=args.drive_id, tenant=args.tenant)
        connection.refresh_token = SecretStr(authorize(connection))
        connections = store.read(identity)
        connections[args.provider] = connection
        store.write(identity, connections)
        print('Account connected for the specified user. Verify it with GET /connections/health using that user\'s CADBridge access token.')
    except (ConfigError, ValueError, OSError):
        # Pydantic and upstream exceptions may contain secret input; do not print raw exceptions.
        print('Connection setup failed. Check configuration, app registration, callback settings, and file access. No credential details were logged.')
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
