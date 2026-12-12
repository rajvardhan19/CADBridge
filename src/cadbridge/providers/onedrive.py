"""OneDrive / SharePoint document libraries via Microsoft Graph (app-only, client credentials).

Confinement: a file is reachable only if walking its parent chain *by id* reaches the
configured root folder's id, inside the configured drive. Items in other drives,
shortcuts to other drives (remoteItem), and anything whose chain ends at the drive root
without passing the root folder are reported as "not found".
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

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

SERVICE = "Microsoft Graph (OneDrive/SharePoint)"
MAX_DEPTH = 64
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9!._-]{1,256}$")
_SELECT = "id,name,size,file,folder,package,remoteItem,root,deleted,lastModifiedDateTime,parentReference,cTag,eTag"


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class OneDriveProvider(StorageProvider):
    name = "onedrive"

    def __init__(
        self,
        *,
        tenant_id: str = "",
        client_id: str = "",
        client_secret: str = "",
        access_token: AccessToken | None = None,
        drive_id: str | None = None,
        site_id: str | None = None,
        root_folder: str = "/",
        graph_base_url: str = "https://graph.microsoft.com/v1.0",
        authority_host: str = "https://login.microsoftonline.com",
        max_file_bytes: int,
        scan_limit: int = 10_000,
        timeout: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        folder_cache_ttl: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not (drive_id or site_id or access_token):
            raise ConfigError("Set ONEDRIVE_DRIVE_ID (or ONEDRIVE_SITE_ID) for the onedrive provider.")
        try:
            self._root_segments = split_relative_path(root_folder, what="ONEDRIVE_ROOT_FOLDER")
        except InvalidArgumentError as exc:
            raise ConfigError(exc.message) from None
        self._graph = graph_base_url.rstrip("/")
        graph = urlsplit(self._graph)
        self._scope = f"{graph.scheme}://{graph.netloc}/.default"
        self._token_url = f"{authority_host.rstrip('/')}/{quote(tenant_id, safe='')}/oauth2/v2.0/token"
        self._client_id = client_id
        self._client_secret = client_secret
        self._drive_id = drive_id
        self._site_id = site_id
        self.root_folder_display = "/" + "/".join(self._root_segments)
        self.max_file_bytes = max_file_bytes
        self.scan_limit = scan_limit
        self._owns_client = http_client is None
        self._client = http_client or new_client(timeout)
        self._sleep = sleep
        self._token = access_token or AccessToken(self._fetch_token, clock=clock)
        self._folders = FolderCache(folder_cache_ttl, clock)
        self._root_id: str | None = None
        self._root_lock = asyncio.Lock()

    # -- auth -----------------------------------------------------------------
    async def _fetch_token(self, client: httpx.AsyncClient) -> tuple[str, float]:
        try:
            response = await client.post(
                self._token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "scope": self._scope,
                },
            )
        except httpx.TransportError:
            raise UpstreamError("Could not reach Microsoft sign-in. Please try again in a moment.") from None
        body = json_or_empty(response)
        if response.status_code != 200 or "access_token" not in body:
            code = str(body.get("error") or f"HTTP {response.status_code}")[:64]
            raise UpstreamError(
                f"Microsoft sign-in failed for the server's app registration ({code}). The administrator should "
                "check MS_TENANT_ID, MS_CLIENT_ID and MS_CLIENT_SECRET, and that the secret has not expired."
            )
        return str(body["access_token"]), float(body.get("expires_in", 3600))

    async def _request(self, url: str, *, params: dict[str, str] | None = None, stream: bool = False,
                       follow_redirects: bool = False) -> httpx.Response:
        return await send(
            self._client,
            "GET",
            url,
            token=self._token,
            service=SERVICE,
            params=params,
            stream=stream,
            follow_redirects=follow_redirects,
            sleep=self._sleep,
        )

    @staticmethod
    def _raise_common(response: httpx.Response) -> None:
        status = response.status_code
        if status == 401:
            raise UpstreamError(
                "Microsoft Graph rejected the server's credentials. The administrator should check the app "
                "registration and its permissions."
            )
        if status == 429 or status >= 500:
            raise UpstreamError("OneDrive/SharePoint is busy or unavailable right now. Please try again shortly.")
        raise UpstreamError(f"OneDrive/SharePoint returned an unexpected response (HTTP {status}).")

    # -- drive and root ---------------------------------------------------------
    async def _drive_base(self) -> str:
        if not self._drive_id:
            url = (f"{self._graph}/sites/{quote(self._site_id, safe=',.')}/drive"
                   if self._site_id else f"{self._graph}/me/drive")
            response = await self._request(url, params={"$select": "id"})
            if response.status_code in (400, 403, 404):
                raise UpstreamError(
                    "The configured SharePoint site (ONEDRIVE_SITE_ID) could not be opened. Check the id and that "
                    "the app has been granted access to the site."
                )
            if response.status_code != 200:
                self._raise_common(response)
            self._drive_id = str(response.json()["id"])
        return f"{self._graph}/drives/{quote(self._drive_id, safe='!')}"

    async def _root(self) -> str:
        if self._root_id:
            return self._root_id
        async with self._root_lock:
            if self._root_id:
                return self._root_id
            drive = await self._drive_base()
            if self._root_segments:
                url = f"{drive}/root:/" + "/".join(quote(s, safe="") for s in self._root_segments)
            else:
                url = f"{drive}/root"
            response = await self._request(url, params={"$select": "id,name,folder,root"})
            if response.status_code == 404:
                raise UpstreamError(
                    f"The configured folder ONEDRIVE_ROOT_FOLDER='{self.root_folder_display}' was not found in the "
                    "drive. The administrator should check the path and ONEDRIVE_DRIVE_ID."
                )
            if response.status_code in (400, 403):
                raise UpstreamError(
                    "The server's app is not allowed to read the configured drive. With Sites.Selected, an "
                    "administrator must grant the app read access to the site (see the README)."
                )
            if response.status_code != 200:
                self._raise_common(response)
            item = response.json()
            if "folder" not in item and "root" not in item:
                raise UpstreamError("ONEDRIVE_ROOT_FOLDER points to a file, not a folder.")
            self._root_id = str(item["id"])
            return self._root_id

    def _same_drive(self, parent: dict[str, Any]) -> bool:
        drive_id = parent.get("driveId")
        return drive_id is None or (self._drive_id is not None and str(drive_id).lower() == self._drive_id.lower())

    async def _get_item(self, item_id: str) -> dict[str, Any] | None:
        if not _ITEM_ID_RE.fullmatch(item_id):
            return None
        drive = await self._drive_base()
        response = await self._request(f"{drive}/items/{quote(item_id, safe='!')}", params={"$select": _SELECT})
        if response.status_code in (400, 403, 404):
            return None
        if response.status_code != 200:
            self._raise_common(response)
        item = response.json()
        return item if isinstance(item, dict) and item.get("id") else None

    async def _relative_path(self, item: dict[str, Any]) -> str | None:
        """Path of `item` relative to the root, or None if it is not inside the root."""
        root_id = await self._root()
        if item.get("id") == root_id:
            return ""
        names = [str(item.get("name", ""))]
        chain: list[tuple[str, str]] = []  # (folder id, name), walking upwards
        parent = item.get("parentReference") or {}
        base: str | None = None
        for _ in range(MAX_DEPTH):
            parent_id = parent.get("id")
            if not parent_id or not self._same_drive(parent):
                break
            if parent_id == root_id:
                base = ""
                break
            known, path = self._folders.get(parent_id)
            if known:
                base = path
                break
            folder = await self._get_item(str(parent_id))
            if folder is None or "root" in folder or "folder" not in folder:
                break
            chain.append((str(parent_id), str(folder.get("name", ""))))
            names.append(str(folder.get("name", "")))
            parent = folder.get("parentReference") or {}

        if base is None:
            for folder_id, _ in chain:
                self._folders.put(folder_id, None)
            return None
        # Cache every folder on the chain with its path, top-down.
        path = base
        for folder_id, folder_name in reversed(chain):
            path = join_path(path, folder_name)
            self._folders.put(folder_id, path)
        return join_path(path, names[0])

    def _to_info(self, item: dict[str, Any], path: str) -> FileInfo:
        modified = item.get("lastModifiedDateTime")
        size = item.get("size")
        return FileInfo(
            id=str(item["id"]),
            name=str(item["name"]),
            path=path,
            size=int(size) if isinstance(size, int) else None,
            modified_time=_parse_time(modified),
            version=f"{modified}|{size}|{item.get('cTag') or item.get('eTag') or ''}",
        )

    # -- interface ----------------------------------------------------------
    async def list_files(self, folder: str | None = None, recursive: bool = False) -> ListResult:
        root_id = await self._root()
        drive = await self._drive_base()
        segments = split_relative_path(folder)
        start_id, start_path = root_id, ""
        if segments:
            url = f"{drive}/items/{quote(root_id, safe='!')}:/" + "/".join(quote(s, safe="") for s in segments)
            response = await self._request(url, params={"$select": _SELECT})
            if response.status_code in (400, 403, 404):
                raise InvalidArgumentError(f"Folder not found: {folder}")
            if response.status_code != 200:
                self._raise_common(response)
            item = response.json()
            path = await self._relative_path(item) if "folder" in item else None
            if path is None:
                raise InvalidArgumentError(f"Folder not found: {folder}")
            start_id, start_path = str(item["id"]), path

        result = ListResult()
        scanned = 0
        queue: deque[tuple[str, str, int]] = deque([(start_id, start_path, 0)])
        while queue:
            folder_id, folder_path, depth = queue.popleft()
            url: str | None = f"{drive}/items/{quote(folder_id, safe='!')}/children"
            params: dict[str, str] | None = {"$select": _SELECT, "$top": "200"}
            while url:
                response = await self._request(url, params=params)
                if response.status_code != 200:
                    self._raise_common(response)
                page = response.json()
                for child in page.get("value", []):
                    scanned += 1
                    if scanned > self.scan_limit:
                        result.truncated = True
                        return result
                    if "remoteItem" in child or "package" in child or child.get("deleted"):
                        continue
                    if not self._same_drive(child.get("parentReference") or {}):
                        continue
                    child_path = join_path(folder_path, str(child.get("name", "")))
                    if "folder" in child:
                        self._folders.put(str(child["id"]), child_path)
                        if recursive and depth + 1 < MAX_DEPTH:
                            queue.append((str(child["id"]), child_path, depth + 1))
                    elif "file" in child and is_cad_name(str(child.get("name", ""))):
                        result.files.append(self._to_info(child, child_path))
                next_link = page.get("@odata.nextLink")
                # Only follow pagination links back to Graph itself.
                url = next_link if isinstance(next_link, str) and next_link.startswith(self._graph + "/") else None
                params = None
        return result

    async def get_metadata(self, file_id: str) -> FileInfo:
        item = await self._get_item(file_id)
        if item is None or "remoteItem" in item or item.get("deleted"):
            raise NotFoundError()
        path = await self._relative_path(item)
        if path is None:
            raise NotFoundError()
        if "file" not in item or "package" in item:
            raise NotFoundError("That id is a folder, not a drawing. Use list_drawings with folder=... to look inside.")
        if not is_cad_name(str(item.get("name", ""))):
            raise UnsupportedFileError("Only .dwg and .dxf files can be read.")
        return self._to_info(item, path)

    async def download(self, file_id: str) -> bytes:
        info = await self.get_metadata(file_id)  # re-checks confinement
        if info.size is not None and info.size > self.max_file_bytes:
            raise FileTooLargeError(info.size, self.max_file_bytes)
        drive = await self._drive_base()
        # Graph answers with a redirect to a pre-authenticated URL; httpx drops our
        # Authorization header when the redirect leaves the Graph host.
        response = await self._request(
            f"{drive}/items/{quote(info.id, safe='!')}/content", stream=True, follow_redirects=True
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
