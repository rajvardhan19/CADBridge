"""Pluggable authentication layer.

v1 ships `StaticTokenAuthenticator`: a shared bearer token (CADBRIDGE_API_TOKEN),
compared in constant time. The middleware only depends on the `Authenticator`
protocol, so a v2 per-user OAuth authenticator (validating access tokens issued by
Entra ID / Google, and exposing OAuth protected-resource metadata) can be dropped in
without touching the tools or providers. See README, "Security model".
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from typing import Protocol

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from cadbridge.logs import log_event
from cadbridge.ratelimit import TokenBucketLimiter

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    """Who is calling. `id` is a stable, non-secret identifier used for rate limiting and logs."""

    id: str
    auth_type: str
    scopes: frozenset[str] = field(default_factory=frozenset)


class Authenticator(Protocol):
    async def authenticate(self, headers: Headers) -> Principal | None:
        """Return the caller, or None if the request is not authenticated."""
        ...

    def challenge(self) -> str:
        """Value for the WWW-Authenticate header on 401 responses."""
        ...


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


class StaticTokenAuthenticator:
    """Accepts `Authorization: Bearer <token>` for one or more configured tokens.

    Tokens are compared as SHA-256 digests with `hmac.compare_digest`, so the check takes the
    same time whatever the input, and every configured token is always compared (no early exit).
    Several tokens allow rotation: deploy old+new, move clients, then remove the old one.
    """

    def __init__(self, tokens: list[str]) -> None:
        if not tokens:
            raise ValueError("at least one token is required")
        self._tokens = [(_digest(t), Principal(id="token-" + hashlib.sha256(t.encode()).hexdigest()[:12],
                                               auth_type="static_token")) for t in tokens]

    async def authenticate(self, headers: Headers) -> Principal | None:
        value = headers.get("authorization")
        if not value:
            return None
        scheme, _, credential = value.partition(" ")
        if scheme.lower() != "bearer" or not credential.strip():
            return None
        presented = _digest(credential.strip())
        match: Principal | None = None
        for expected, principal in self._tokens:
            if hmac.compare_digest(presented, expected):
                match = principal
        return match

    def challenge(self) -> str:
        return 'Bearer realm="cadbridge"'


class AuthMiddleware:
    """ASGI middleware: authenticate every HTTP request except public paths, then rate-limit."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        authenticator: Authenticator,
        limiter: TokenBucketLimiter | None = None,
        public_paths: frozenset[str] = frozenset({"/healthz"}),
    ) -> None:
        self.app = app
        self.authenticator = authenticator
        self.limiter = limiter
        self.public_paths = public_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in self.public_paths:
            await self.app(scope, receive, send)
            return
        principal = await self.authenticator.authenticate(Headers(scope=scope))
        if principal is None:
            log_event(logger, logging.WARNING, "auth_rejected", path=scope.get("path"), method=scope.get("method"))
            await _json_response(
                send,
                401,
                {"error": "unauthorized", "message": "Missing or invalid bearer token."},
                extra_headers=[(b"www-authenticate", self.authenticator.challenge().encode())],
            )
            return
        if self.limiter is not None:
            allowed, retry_after = self.limiter.check(principal.id)
            if not allowed:
                log_event(logger, logging.WARNING, "rate_limited", principal=principal.id)
                await _json_response(
                    send,
                    429,
                    {"error": "rate_limited", "message": f"Too many requests. Retry in {retry_after} s."},
                    extra_headers=[(b"retry-after", str(retry_after).encode())],
                )
                return
        scope.setdefault("state", {})["principal"] = principal
        await self.app(scope, receive, send)


async def _json_response(send: Send, status: int, body: dict, extra_headers: list[tuple[bytes, bytes]]) -> None:
    payload = json.dumps(body).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        (b"cache-control", b"no-store"),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})
