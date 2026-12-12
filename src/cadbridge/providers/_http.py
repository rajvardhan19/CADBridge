"""HTTP helpers shared by the cloud providers: token caching, retries, capped downloads."""

from __future__ import annotations

import asyncio
import email.utils
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from cadbridge import __version__
from cadbridge.errors import FileTooLargeError, UpstreamError

USER_AGENT = f"CADBridge/{__version__}"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 30.0

Sleep = Callable[[float], Awaitable[None]]


def new_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=min(15.0, timeout)),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
    )


class AccessToken:
    """Caches an OAuth access token and refreshes it shortly before it expires."""

    def __init__(
        self,
        fetch: Callable[[httpx.AsyncClient], Awaitable[tuple[str, float]]],
        *,
        clock: Callable[[], float] = time.monotonic,
        skew: float = 300.0,
    ) -> None:
        self._fetch = fetch
        self._clock = clock
        self._skew = skew
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, client: httpx.AsyncClient) -> str:
        if self._token and self._clock() < self._expires_at:
            return self._token
        async with self._lock:
            if self._token and self._clock() < self._expires_at:
                return self._token
            token, ttl = await self._fetch(client)
            self._token = token
            self._expires_at = self._clock() + max(ttl - self._skew, ttl / 2)
            return token

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0


def retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        seconds = parsed.timestamp() - time.time()
    return max(0.0, min(seconds, MAX_RETRY_AFTER))


def backoff(attempt: int) -> float:
    return min(0.5 * 2 ** (attempt - 1), 8.0) + random.uniform(0, 0.25)


def json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    token: AccessToken,
    service: str,
    params: dict[str, str] | None = None,
    stream: bool = False,
    follow_redirects: bool = False,
    retries: int = 3,
    sleep: Sleep = asyncio.sleep,
    is_retryable: Callable[[httpx.Response], bool] | None = None,
) -> httpx.Response:
    """Send an authenticated request with retries for throttling, 5xx and network errors.

    A 401 triggers one token refresh. The caller owns the returned response (and must close
    it when `stream=True`).
    """
    attempt = 0
    refreshed = False
    while True:
        bearer = await token.get(client)
        request = client.build_request(method, url, params=params, headers={"Authorization": f"Bearer {bearer}"})
        try:
            response = await client.send(request, stream=stream, follow_redirects=follow_redirects)
        except httpx.TransportError:
            if attempt < retries:
                attempt += 1
                await sleep(backoff(attempt))
                continue
            raise UpstreamError(f"Could not reach {service}. Please try again in a moment.") from None

        if response.status_code == 401 and not refreshed:
            refreshed = True
            await response.aclose()
            token.invalidate()
            continue
        if stream and response.status_code >= 400:
            await response.aread()  # error bodies are small; needed for is_retryable
        retryable = response.status_code in RETRY_STATUSES or bool(is_retryable and is_retryable(response))
        if retryable and attempt < retries:
            delay = retry_after_seconds(response)
            await response.aclose()
            attempt += 1
            await sleep(delay if delay is not None else backoff(attempt))
            continue
        return response


async def read_limited(response: httpx.Response, max_bytes: int) -> bytes:
    """Read a streamed body, refusing anything larger than max_bytes."""
    try:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise FileTooLargeError(int(declared), max_bytes)
        buffer = bytearray()
        async for chunk in response.aiter_bytes():
            buffer += chunk
            if len(buffer) > max_bytes:
                raise FileTooLargeError(None, max_bytes)
        return bytes(buffer)
    finally:
        await response.aclose()


class FolderCache:
    """Remembers which folder ids lie inside the root (and their relative paths) for a while.

    Entries expire so a folder moved out of the root stops being trusted after `ttl` seconds.
    """

    def __init__(self, ttl: float = 300.0, clock: Callable[[], float] = time.monotonic, max_entries: int = 50_000):
        self.ttl = ttl
        self._clock = clock
        self._max = max_entries
        self._entries: dict[str, tuple[float, str | None]] = {}

    def get(self, folder_id: str) -> tuple[bool, str | None]:
        """Return (known, relative_path). A known entry with path None means 'outside the root'."""
        entry = self._entries.get(folder_id)
        if entry is None:
            return False, None
        expires, path = entry
        if self._clock() > expires:
            del self._entries[folder_id]
            return False, None
        return True, path

    def put(self, folder_id: str, path: str | None) -> None:
        if len(self._entries) >= self._max:
            self._entries.clear()
        self._entries[folder_id] = (self._clock() + self.ttl, path)
