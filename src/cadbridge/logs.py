"""Structured JSON logging.

Policy: log request ids, tool names, durations, providers, file ids and status codes.
Never log secrets, request headers, or anything read from a drawing. Exception
*messages* are never logged either (they can quote file contents); only the
exception type and the stack frames are.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str | None] = ContextVar("cadbridge_request_id", default=None)

#: Internal header the request middleware injects so tool handlers can read the
#: request id even when the MCP session runs in a different task.
REQUEST_ID_HEADER = "x-cadbridge-request-id"

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def new_request_id() -> str:
    return uuid.uuid4().hex


def sanitize_request_id(value: str | None) -> str | None:
    """Accept a client-supplied X-Request-ID only if it is short and harmless."""
    if value and _REQUEST_ID_RE.fullmatch(value):
        return value
    return None


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
            frames = "".join(traceback.format_tb(record.exc_info[2]))
            payload["traceback"] = frames[-4000:]
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # Third-party loggers that would print URLs, argument names or drawing details.
    for name in ("httpx", "httpcore", "mcp", "uvicorn.access", "matplotlib", "PIL"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("ezdxf").setLevel(logging.ERROR)


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    logger.log(level, event, extra={"fields": fields})
