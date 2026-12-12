"""Google Drive (API v3) with a service account and the read-only Drive scope.

The user shares one folder with the service account's email (Viewer). Confinement: a
file is reachable only if one of its parent chains, walked by id, reaches
GDRIVE_ROOT_FOLDER_ID. Shortcuts, Google-native files, folders and trashed items are
never downloaded.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import jwt

from cadbridge.errors import (
    ConfigError,
    FileTooLargeError,
    InvalidArgumentError,
    NotFoundError,
    UnsupportedFileError,
    UpstreamError,
)
from cadbridge.providers._http import AccessToken, FolderCache, Sleep, json_or_empty, new_client, read_limited, send
from cadbridge.providers.base import FileInfo, ListResult, StorageProvider, is_cad_name, join_path, split_relative_path

DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
SERVICE = "Google Drive"
MAX_DEPTH = 64
MAX_PARENTS = 10
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_FILE_FIELDS = "id,name,mimeType,size,modifiedTime,parents,trashed,md5Checksum"
_RATE_LIMIT_REASONS = {"userRateLimitExceeded", "rateLimitExceeded", "sharingRateLimitExceeded"}


def load_service_account(value: str) -> dict[str, Any]:
    """Load a service-account key from a file path (or inline JSON). Never echoes key material."""
    text = value.strip()
    if not text.startswith("{"):
        path = Path(text).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            raise ConfigError(f"GOOGLE_SERVICE_ACCOUNT_JSON: cannot read the key file at {path}.") from None
    try:
        info = json.loads(text)
    except json.JSONDecodeError:
        raise ConfigError("GOOGLE_SERVICE_ACCOUNT_JSON is not a valid JSON key file.") from None
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise ConfigError("GOOGLE_SERVICE_ACCOUNT_JSON must be a service-account key (\"type\": \"service_account\").")
    if not info.get("client_email") or not info.get("private_key"):
        raise ConfigError("The service-account key is missing client_email or private_key.")
    token_uri = info.get("token_uri") or DEFAULT_TOKEN_URI
    parts = urlsplit(token_uri)
    if parts.scheme != "https" or not (parts.hostname or "").endswith(".googleapis.com"):
        raise ConfigError("The service-account key has an unexpected token_uri; expected a googleapis.com URL.")
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        load_pem_private_key(str(info["private_key"]).encode(), password=None)
    except Exception:
        raise ConfigError("The service-account private_key could not be loaded.") from None
    info["token_uri"] = token_uri
    return info


def _escape_query_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _error_reasons(response: httpx.Response) -> set[str]:
    error = json_or_empty(response).get("error")
    if not isinstance(error, dict):
        return set()
    return {str(e.get("reason")) for e in error.get("errors", []) if isinstance(e, dict)}


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 403 and bool(_error_reasons(response) & _RATE_LIMIT_REASONS)


class GoogleDriveProvider(StorageProvider):
    name = "gdrive"

    def __init__(
        self,
        *,
        service_account: dict[str, Any] | None = None,
        access_token: AccessToken | None = None,
        root_folder_id: str,
        max_file_bytes: int,
        scan_limit: int = 10_000,
        timeout: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        folder_cache_ttl: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        api_base: str = DRIVE_API,
    ) -> None:
        if not _ID_RE.fullmatch(root_folder_id or ""):
            raise ConfigError("GDRIVE_ROOT_FOLDER_ID does not look like a Google Drive folder id.")
        if service_account is None and access_token is None:
            raise ConfigError("A service account or delegated token source is required.")
        service_account = service_account or {}
        self._root_id = root_folder_id
        self._email = str(service_account.get("client_email", ""))
        self._private_key = str(service_account.get("private_key", ""))
        self._key_id = service_account.get("private_key_id")
        self._token_uri = str(service_account.get("token_uri") or DEFAULT_TOKEN_URI)
        self._api = api_base.rstrip("/")
        self.max_file_bytes = max_file_bytes
        self.scan_limit = scan_limit
        self._owns_client = http_client is None
        self._client = http_client or new_client(timeout)
        self._sleep = sleep
        self._token = access_token or AccessToken(self._fetch_token, clock=clock)
        self._folders = FolderCache(folder_cache_ttl, clock)

    @property
    def service_account_email(self) -> str:
        return self._email

    # -- auth -------------------------------------------------------------------
    async def _fetch_token(self, client: httpx.AsyncClient) -> tuple[str, float]:
        now = int(time.time())
        claims = {"iss": self._email, "scope": SCOPE, "aud": self._token_uri, "iat": now, "exp": now + 3600}
        headers = {"kid": str(self._key_id)} if self._key_id else None
        assertion = jwt.encode(claims, self._private_key, algorithm="RS256", headers=headers)
        try:
            response = await client.post(
                self._token_uri,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
        except httpx.TransportError:
            raise UpstreamError("Could not reach Google sign-in. Please try again in a moment.") from None
        body = json_or_empty(response)
        if response.status_code != 200 or "access_token" not in body:
            code = str(body.get("error") or f"HTTP {response.status_code}")[:64]
            raise UpstreamError(
                f"Google sign-in failed for the service account ({code}). The administrator should check "
                "GOOGLE_SERVICE_ACCOUNT_JSON and that the key has not been deleted or disabled."
            )
        return str(body["access_token"]), float(body.get("expires_in", 3600))

    async def _get(self, url: str, params: dict[str, str], *, stream: bool = False) -> httpx.Response:
        return await send(
            self._client,
            "GET",
            url,
            token=self._token,
            service=SERVICE,
            params=params,
            stream=stream,
            sleep=self._sleep,
            is_retryable=_is_rate_limited,
        )

    @staticmethod
    def _raise_common(response: httpx.Response) -> None:
        status = response.status_code
        if status == 401:
            raise UpstreamError("Google Drive rejected the service account's credentials.")
        if status == 429 or status >= 500 or _is_rate_limited(response):
            raise UpstreamError("Google Drive is busy or unavailable right now. Please try again shortly.")
        raise UpstreamError(f"Google Drive returned an unexpected response (HTTP {status}).")

    async def _get_file(self, file_id: str, fields: str = _FILE_FIELDS) -> dict[str, Any] | None:
        if not _ID_RE.fullmatch(file_id):
            return None
        response = await self._get(
            f"{self._api}/files/{quote(file_id, safe='')}", {"fields": fields, "supportsAllDrives": "true"}
        )
        if response.status_code in (400, 404) or (response.status_code == 403 and not _is_rate_limited(response)):
            return None
        if response.status_code != 200:
            self._raise_common(response)
        item = response.json()
        return item if isinstance(item, dict) and item.get("id") else None

    async def _list(self, query: str, fields: str, page_token: str | None, page_size: int = 1000) -> dict[str, Any]:
        params = {
            "q": query,
            "fields": fields,
            "pageSize": str(page_size),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "corpora": "allDrives",
        }
        if page_token:
            params["pageToken"] = page_token
        response = await self._get(f"{self._api}/files", params)
        if response.status_code == 404:
            raise UpstreamError(
                "The configured Google Drive folder (GDRIVE_ROOT_FOLDER_ID) was not found. Share it with the "
                f"service account ({self._email}) and check the id."
            )
        if response.status_code != 200:
            self._raise_common(response)
        return response.json()

    # -- confinement --------------------------------------------------------------
    async def _folder_path(self, folder_id: str) -> str | None:
        chain: list[tuple[str, str]] = []
        current = folder_id
        base: str | None = None
        for _ in range(MAX_DEPTH):
            if current == self._root_id:
                base = ""
                break
            known, path = self._folders.get(current)
            if known:
                base = path
                break
            folder = await self._get_file(current, fields="id,name,parents,mimeType,trashed")
            if folder is None or folder.get("mimeType") != FOLDER_MIME or folder.get("trashed"):
                break
            chain.append((current, str(folder.get("name", ""))))
            parents = folder.get("parents") or []
            if not parents:
                break  # reached a drive root without passing the configured folder
            current = str(parents[0])
        if base is None:
            for fid, _ in chain:
                self._folders.put(fid, None)
            return None
        path = base
        for fid, name in reversed(chain):
            path = join_path(path, name)
            self._folders.put(fid, path)
        return path

    async def _relative_path(self, item: dict[str, Any]) -> str | None:
        if item.get("id") == self._root_id:
            return ""
        for parent_id in (item.get("parents") or [])[:MAX_PARENTS]:
            parent_path = await self._folder_path(str(parent_id))
            if parent_path is not None:
                return join_path(parent_path, str(item.get("name", "")))
        return None

    def _to_info(self, item: dict[str, Any], path: str) -> FileInfo:
        size_raw = item.get("size")
        size = int(size_raw) if isinstance(size_raw, (str, int)) and str(size_raw).isdigit() else None
        modified = item.get("modifiedTime")
        return FileInfo(
            id=str(item["id"]),
            name=str(item["name"]),
            path=path,
            size=size,
            modified_time=_parse_time(modified),
            version=f"{modified}|{size}|{item.get('md5Checksum') or ''}",
        )

    # -- interface ------------------------------------------------------------------
    async def check_access(self) -> None:
        item = await self._get_file(self._root_id)
        if not item or item.get('trashed') or item.get('mimeType') != FOLDER_MIME:
            raise UpstreamError('The selected Google Drive folder is unavailable. Reconnect or select an accessible folder.')

    async def list_files(self, folder: str | None = None, recursive: bool = False) -> ListResult:
        start_id, start_path = self._root_id, ""
        for segment in split_relative_path(folder):
            query = (
                f"'{start_id}' in parents and name = '{_escape_query_value(segment)}' "
                f"and mimeType = '{FOLDER_MIME}' and trashed = false"
            )
            found = (await self._list(query, "files(id,name)", None, page_size=10)).get("files") or []
            if not found:
                raise InvalidArgumentError(f"Folder not found: {folder}")
            start_id = str(found[0]["id"])
            start_path = join_path(start_path, str(found[0]["name"]))
            self._folders.put(start_id, start_path)

        result = ListResult()
        scanned = 0
        queue: deque[tuple[str, str, int]] = deque([(start_id, start_path, 0)])
        while queue:
            folder_id, folder_path, depth = queue.popleft()
            page_token: str | None = None
            while True:
                page = await self._list(
                    f"'{folder_id}' in parents and trashed = false",
                    f"nextPageToken,files({_FILE_FIELDS})",
                    page_token,
                )
                for item in page.get("files", []):
                    scanned += 1
                    if scanned > self.scan_limit:
                        result.truncated = True
                        return result
                    mime = str(item.get("mimeType", ""))
                    item_path = join_path(folder_path, str(item.get("name", "")))
                    if mime == FOLDER_MIME:
                        item_id = str(item["id"])
                        if not _ID_RE.fullmatch(item_id):
                            continue
                        self._folders.put(item_id, item_path)
                        if recursive and depth + 1 < MAX_DEPTH:
                            queue.append((item_id, item_path, depth + 1))
                    elif mime.startswith(GOOGLE_NATIVE_PREFIX) or item.get("trashed"):
                        continue  # shortcuts, Docs/Sheets, etc.
                    elif is_cad_name(str(item.get("name", ""))):
                        result.files.append(self._to_info(item, item_path))
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
        return result

    async def get_metadata(self, file_id: str) -> FileInfo:
        item = await self._get_file(file_id)
        if item is None or item.get("trashed"):
            raise NotFoundError()
        path = await self._relative_path(item)
        if path is None:
            raise NotFoundError()
        mime = str(item.get("mimeType", ""))
        if mime == FOLDER_MIME:
            raise NotFoundError("That id is a folder, not a drawing. Use list_drawings with folder=... to look inside.")
        if mime == SHORTCUT_MIME:
            raise UnsupportedFileError(
                "That id is a Google Drive shortcut. Use the id of the original file (it must be inside the shared folder)."
            )
        if mime.startswith(GOOGLE_NATIVE_PREFIX) or not is_cad_name(str(item.get("name", ""))):
            raise UnsupportedFileError("Only .dwg and .dxf files can be read.")
        return self._to_info(item, path)

    async def download(self, file_id: str) -> bytes:
        info = await self.get_metadata(file_id)  # re-checks confinement
        if info.size is not None and info.size > self.max_file_bytes:
            raise FileTooLargeError(info.size, self.max_file_bytes)
        response = await self._get(
            f"{self._api}/files/{quote(info.id, safe='')}", {"alt": "media", "supportsAllDrives": "true"}, stream=True
        )
        if response.status_code == 403 and "cannotDownloadFile" in _error_reasons(response):
            await response.aclose()
            raise UpstreamError(
                "Google Drive does not allow this file to be downloaded (the owner may have disabled downloads)."
            )
        if response.status_code in (403, 404):
            await response.aclose()
            raise NotFoundError()
        if response.status_code != 200:
            await response.aclose()
            self._raise_common(response)
        return await read_limited(response, self.max_file_bytes)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
