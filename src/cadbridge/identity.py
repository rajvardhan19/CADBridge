"""OAuth resource-server authentication. Cloud access tokens are never accepted here."""
from __future__ import annotations

import asyncio
import hashlib
import json

import jwt
from starlette.datastructures import Headers

from cadbridge.auth import Principal


def principal_id(issuer: str, subject: str) -> str:
    return hashlib.sha256(json.dumps([issuer, subject], separators=(',', ':')).encode()).hexdigest()


class OAuthAuthenticator:
    def __init__(self, *, issuer: str, audience: str, jwks_url: str, scope: str):
        self.issuer, self.audience, self.scope = issuer, audience, scope
        self.keys = jwt.PyJWKClient(jwks_url, timeout=5, lifespan=300)
        from urllib.parse import urlsplit
        url = urlsplit(audience)
        self.metadata_url = f'{url.scheme}://{url.netloc}/.well-known/oauth-protected-resource'

    async def authenticate(self, headers: Headers) -> Principal | None:
        scheme, _, token = headers.get('authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not token or len(token) > 16384:
            return None
        try:
            # The configured JWKS URL is the only key source. Never follow JWT jku/x5u headers.
            key = await asyncio.to_thread(self.keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(token, key.key, algorithms=['RS256', 'ES256'],
                                issuer=self.issuer, audience=self.audience,
                                options={'require': ['exp', 'iat', 'iss', 'aud', 'sub']})
            subject = claims['sub']
            scope = claims.get('scope', claims.get('scp', ''))
            if not isinstance(subject, str) or not subject or not isinstance(scope, str):
                return None
            scopes = frozenset(scope.split())
            if self.scope not in scopes:
                return None
            return Principal(id=principal_id(self.issuer, subject), auth_type='oauth', scopes=scopes)
        except (jwt.PyJWTError, ValueError, TypeError, OSError):
            return None

    def challenge(self) -> str:
        return f'Bearer resource_metadata="{self.metadata_url}", scope="{self.scope}"'
