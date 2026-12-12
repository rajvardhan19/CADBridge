"""Request-id and access-log middleware."""

from __future__ import annotations

import logging
import time

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cadbridge.logs import REQUEST_ID_HEADER, log_event, new_request_id, request_id_var, sanitize_request_id

logger = logging.getLogger("cadbridge.access")


class RequestContextMiddleware:
    """Assigns a request id, exposes it to handlers and in the response, and logs one access line.

    The id is injected as an internal request header (`x-cadbridge-request-id`) replacing any
    client-supplied value, so tool handlers can read it from the MCP request context.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = Headers(scope=scope)
        request_id = sanitize_request_id(incoming.get("x-request-id")) or new_request_id()
        internal = REQUEST_ID_HEADER.encode()
        scope["headers"] = [(k, v) for k, v in scope.get("headers", []) if k.lower() != internal]
        scope["headers"].append((internal, request_id.encode()))
        scope.setdefault("state", {})["request_id"] = request_id

        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_holder = {"status": 500}

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            if scope.get("path") != "/healthz":
                log_event(
                    logger,
                    logging.INFO,
                    "http_request",
                    principal=getattr(scope.get("state", {}).get("principal"), "id", None),
                    method=scope.get("method"),
                    path=scope.get("path"),
                    status=status_holder["status"],
                    duration_ms=round((time.perf_counter() - started) * 1000),
                )
            request_id_var.reset(token)
