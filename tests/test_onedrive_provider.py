"""OneDrive/SharePoint provider against a fake Microsoft Graph (mocked HTTP)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from mcp import Client

from cadbridge.cache import DiskCache
from cadbridge.cad.converter import NoConverter
from cadbridge.config import Settings
from cadbridge.errors import (
    ConfigError,
    FileTooLargeError,
    InvalidArgumentError,
    NotFoundError,
    UnsupportedFileError,
    UpstreamError,
)
from cadbridge.providers.onedrive import OneDriveProvider
from cadbridge.server import build_mcp
from cadbridge.service import DrawingService
from tests.conftest import call, error_text

pytestmark = pytest.mark.anyio

DRIVE = "b!drive1"
GRAPH = "https://graph.microsoft.com/v1.0"
SECRET = "client-secret-value-123"


class FakeGraph:
    def __init__(self, dxf_bytes: bytes) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.children: dict[str, list[str]] = defaultdict(list)
        self.content: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []
        self.download_auth: list[str | None] = []
        self.token_calls = 0
        self.token_status = 200
        self.queued_statuses: list[int] = []
        self.page_size = 2
        self.add("ROOT0", "root", None, kind="root")
        self.add("PRJ", "Projects", "ROOT0", kind="folder")
        self.add("DRW", "Drawings", "PRJ", kind="folder")
        self.add("FA", "A.dxf", "DRW", data=dxf_bytes)
        self.add("FB", "B.dwg", "DRW", data=b"AC1032" + b"\x00" * 10)
        self.add("FN", "notes.pdf", "DRW", data=b"%PDF")
        self.add("SUB", "Sub", "DRW", kind="folder")
        self.add("FC", "C.dxf", "SUB", data=dxf_bytes)
        self.add("FC2", "C2.dxf", "SUB", data=dxf_bytes)
        self.add("SC", "Shortcut.dxf", "DRW", extra={"remoteItem": {"id": "X", "parentReference": {"driveId": "b!x"}}})
        self.add("FS", "Secret.dxf", "PRJ", data=dxf_bytes)
        self.add("DRW2", "Drawings2", "PRJ", kind="folder")
        self.add("FX", "X.dxf", "DRW2", data=dxf_bytes)
        self.add("FO", "Other.dxf", "ROOT0", data=dxf_bytes)
        self.add("FD", "ForeignDrive.dxf", "DRW", data=dxf_bytes, drive="b!otherdrive")

    def add(self, item_id: str, name: str, parent: str | None, *, kind: str = "file", data: bytes = b"",
            extra: dict | None = None, drive: str = DRIVE) -> None:
        item: dict[str, Any] = {
            "id": item_id,
            "name": name,
            "lastModifiedDateTime": "2026-05-01T10:00:00Z",
            "cTag": f"c:{item_id}:1",
        }
        if parent:
            item["parentReference"] = {"id": parent, "driveId": drive}
        if kind == "root":
            item["root"] = {}
            item["folder"] = {"childCount": 0}
        elif kind == "folder":
            item["folder"] = {"childCount": 0}
        else:
            item["file"] = {"mimeType": "application/octet-stream"}
            item["size"] = len(data)
            self.content[item_id] = data
        item.update(extra or {})
        self.items[item_id] = item
        if parent:
            self.children[parent].append(item_id)

    def _by_path(self, start: str, rel: str) -> dict[str, Any] | None:
        current = start
        for name in [p for p in rel.split("/") if p]:
            match = next((c for c in self.children[current] if self.items[c]["name"] == name), None)
            if match is None:
                return None
            current = match
        return self.items[current]

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "login.microsoftonline.com":
            self.token_calls += 1
            form = parse_qs(request.content.decode())
            assert form["client_secret"] == [SECRET] and form["grant_type"] == ["client_credentials"]
            assert form["scope"] == ["https://graph.microsoft.com/.default"]
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client",
                                                               "error_description": f"bad secret {SECRET}"})
            return httpx.Response(200, json={"access_token": f"tok{self.token_calls}", "expires_in": 3600})
        if url.host == "download.example":
            self.download_auth.append(request.headers.get("authorization"))
            return httpx.Response(200, content=self.content[url.path.strip("/")])

        assert url.host == "graph.microsoft.com"
        path = url.path.removeprefix("/v1.0")
        self.requests.append((request.method, path))
        if request.headers["authorization"] == "Bearer expired":
            return httpx.Response(401)
        assert request.headers["authorization"].startswith("Bearer tok")
        if self.queued_statuses:
            status = self.queued_statuses.pop(0)
            return httpx.Response(status, headers={"Retry-After": "0"}, json={"error": {"code": "x"}})

        if path == "/sites/contoso.sharepoint.com,1,2/drive":
            return httpx.Response(200, json={"id": DRIVE})
        prefix = f"/drives/{DRIVE}"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        rest = path[len(prefix):]
        if rest == "/root":
            return httpx.Response(200, json=self.items["ROOT0"])
        if rest.startswith("/root:/"):
            item = self._by_path("ROOT0", rest[len("/root:/"):].rstrip(":"))
            return httpx.Response(200, json=item) if item else httpx.Response(404)
        if rest.startswith("/items/"):
            tail = rest[len("/items/"):]
            if ":/" in tail:
                item_id, rel = tail.split(":/", 1)
                item = self._by_path(item_id, rel.rstrip(":"))
                return httpx.Response(200, json=item) if item else httpx.Response(404)
            parts = tail.split("/")
            item_id = parts[0]
            if item_id not in self.items:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            if len(parts) == 1:
                return httpx.Response(200, json=self.items[item_id])
            if parts[1] == "children":
                kids = self.children[item_id]
                page = int(url.params.get("page", "0"))
                chunk = kids[page * self.page_size:(page + 1) * self.page_size]
                body: dict[str, Any] = {"value": [self.items[k] for k in chunk]}
                if (page + 1) * self.page_size < len(kids):
                    body["@odata.nextLink"] = f"{GRAPH}{path}?page={page + 1}"
                return httpx.Response(200, json=body)
            if parts[1] == "content":
                return httpx.Response(302, headers={"Location": f"https://download.example/{item_id}"})
        return httpx.Response(400)


@pytest.fixture
def graph(sample_root: Path) -> FakeGraph:
    return FakeGraph((sample_root / "plans" / "Level-2.dxf").read_bytes())


def make_provider(graph: FakeGraph, **overrides: Any) -> OneDriveProvider:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    kwargs: dict[str, Any] = dict(
        tenant_id="tenant-1",
        client_id="client-1",
        client_secret=SECRET,
        drive_id=DRIVE,
        root_folder="/Projects/Drawings",
        max_file_bytes=10 * 1024 * 1024,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(graph.handle)),
        sleep=fake_sleep,
    )
    kwargs.update(overrides)
    provider = OneDriveProvider(**kwargs)
    provider.sleeps = sleeps  # type: ignore[attr-defined]
    return provider


async def test_lists_only_cad_files_in_root(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    result = await provider.list_files()
    assert sorted((f.id, f.path) for f in result.files) == [("FA", "A.dxf"), ("FB", "B.dwg")]
    info = next(f for f in result.files if f.id == "FA")
    assert info.size and info.modified_time and info.modified_time.year == 2026
    assert "2026-05-01" in info.version and "c:FA:1" in info.version


async def test_recursive_listing_follows_pagination(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    result = await provider.list_files(recursive=True)
    assert sorted(f.path for f in result.files) == ["A.dxf", "B.dwg", "Sub/C.dxf", "Sub/C2.dxf"]
    pages = [p for m, p in graph.requests if p.endswith("/items/DRW/children")]
    assert len(pages) >= 3  # DRW has 6 children, page size 2


async def test_foreign_next_link_is_not_followed(graph: FakeGraph) -> None:
    original = graph.handle

    def evil(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.url.path.endswith("/children") and request.url.host == "graph.microsoft.com":
            body = response.json()
            body["@odata.nextLink"] = "https://attacker.example/steal"
            return httpx.Response(200, json=body)
        assert request.url.host != "attacker.example"
        return response

    graph.handle = evil  # type: ignore[method-assign]
    provider = make_provider(graph, http_client=httpx.AsyncClient(transport=httpx.MockTransport(evil)))
    await provider.list_files()


async def test_subfolder_listing(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    result = await provider.list_files("Sub")
    assert sorted(f.path for f in result.files) == ["Sub/C.dxf", "Sub/C2.dxf"]
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("../Drawings2")
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("NoSuchFolder")
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("A.dxf")  # a file is not a folder


async def test_metadata_walks_parents_and_caches_folders(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    info = await provider.get_metadata("FC")
    assert info.path == "Sub/C.dxf"
    before = [p for _, p in graph.requests if p.endswith("/items/SUB")]
    assert len(before) == 1
    info2 = await provider.get_metadata("FC2")
    assert info2.path == "Sub/C2.dxf"
    assert len([p for _, p in graph.requests if p.endswith("/items/SUB")]) == 1  # served from the folder cache


OUTSIDE_IDS = ["FS", "FX", "FO", "FD", "SC", "PRJ", "DRW2", "ROOT0", "NOPE"]


@pytest.mark.parametrize("file_id", OUTSIDE_IDS)
async def test_items_outside_root_are_not_found(graph: FakeGraph, file_id: str) -> None:
    provider = make_provider(graph)
    with pytest.raises(NotFoundError):
        await provider.get_metadata(file_id)
    with pytest.raises(NotFoundError):
        await provider.download(file_id)
    assert not any(p.endswith(f"/items/{file_id}/content") for _, p in graph.requests)
    assert graph.download_auth == []


CRAFTED_IDS = ["../FS", "FA/../../FS", "FS?x=1", "items/FS", "root:/Projects/Secret.dxf", "FA#", "", "a" * 300,
               "FA%2F..%2FFS", "FA\x00"]


@pytest.mark.parametrize("file_id", CRAFTED_IDS)
async def test_crafted_ids_never_reach_graph(graph: FakeGraph, file_id: str) -> None:
    provider = make_provider(graph)
    await provider.list_files()  # warm up (token + root)
    graph.requests.clear()
    with pytest.raises(NotFoundError):
        await provider.get_metadata(file_id)
    assert graph.requests == []


async def test_root_folder_item_is_a_folder_not_a_file(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    with pytest.raises(NotFoundError, match="folder"):
        await provider.get_metadata("SUB")


async def test_non_cad_file_in_root(graph: FakeGraph) -> None:
    with pytest.raises(UnsupportedFileError):
        await make_provider(graph).get_metadata("FN")


async def test_download_follows_redirect_without_leaking_token(graph: FakeGraph, sample_root: Path) -> None:
    provider = make_provider(graph)
    data = await provider.download("FA")
    assert data == (sample_root / "plans" / "Level-2.dxf").read_bytes()
    assert graph.download_auth == [None]  # Authorization dropped on the cross-host redirect


async def test_size_limits(graph: FakeGraph) -> None:
    provider = make_provider(graph, max_file_bytes=10)
    with pytest.raises(FileTooLargeError):
        await provider.download("FA")
    # Metadata understating the size: the streamed body is still capped.
    graph.items["FA"]["size"] = 5
    with pytest.raises(FileTooLargeError):
        await provider.download("FA")


async def test_throttling_is_retried_with_retry_after(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    await provider.list_files()
    graph.queued_statuses = [429, 503]
    info = await provider.get_metadata("FA")
    assert info.name == "A.dxf"
    assert provider.sleeps == [0.0, 0.0]  # honoured Retry-After: 0


async def test_persistent_throttling_gives_friendly_error(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    await provider.list_files()
    graph.queued_statuses = [503] * 10
    with pytest.raises(UpstreamError, match="busy or unavailable"):
        await provider.get_metadata("FA")


async def test_401_refreshes_token_once(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    await provider.list_files()
    provider._token._token = "expired"  # simulate an expired token
    info = await provider.get_metadata("FA")
    assert info.id == "FA" and graph.token_calls == 2


async def test_token_failure_message_has_no_secret(graph: FakeGraph) -> None:
    graph.token_status = 401
    with pytest.raises(UpstreamError) as info:
        await make_provider(graph).list_files()
    assert "invalid_client" in info.value.message and "MS_CLIENT_SECRET" in info.value.message
    assert SECRET not in info.value.message


async def test_missing_root_folder(graph: FakeGraph) -> None:
    with pytest.raises(UpstreamError, match="ONEDRIVE_ROOT_FOLDER='/Projects/Missing'"):
        await make_provider(graph, root_folder="/Projects/Missing").list_files()


async def test_root_folder_config_rejects_traversal(graph: FakeGraph) -> None:
    with pytest.raises(ConfigError):
        make_provider(graph, root_folder="/Projects/../Secret")


async def test_whole_drive_root_and_site_id(graph: FakeGraph) -> None:
    provider = make_provider(graph, drive_id=None, site_id="contoso.sharepoint.com,1,2", root_folder="/")
    result = await provider.list_files()
    assert [f.path for f in result.files] == ["Other.dxf"]
    info = await provider.get_metadata("FC")
    assert info.path == "Projects/Drawings/Sub/C.dxf"


async def test_tools_end_to_end_with_mocked_graph(graph: FakeGraph, tmp_path: Path) -> None:
    provider = make_provider(graph)
    service = DrawingService(
        providers={"onedrive": provider},
        converter=NoConverter(),
        cache=DiskCache(tmp_path / "cache", 10**8),
        max_file_bytes=10**8,
        default_provider="onedrive",
    )
    settings = Settings(_env_file=None, cadbridge_api_token="t" * 40, default_provider="onedrive")
    async with Client(build_mcp(settings, service)) as client:
        _, data = await call(client, "list_drawings", {"recursive": True})
        assert data["provider"] == "onedrive" and data["total"] == 4
        result, data = await call(client, "get_drawing_summary", {"file_id": "FA"})
        assert not result.is_error and data["file"]["path"] == "A.dxf"
        result, _ = await call(client, "get_drawing_summary", {"file_id": "FS"})
        assert "File not found" in error_text(result)
        result, _ = await call(client, "extract_text", {"file_id": "FA", "provider": "onedrive"})
        assert not result.is_error


async def test_only_reads_are_sent_to_graph(graph: FakeGraph) -> None:
    provider = make_provider(graph)
    await provider.list_files(recursive=True)
    await provider.get_metadata("FC")
    await provider.download("FA")
    assert graph.requests and {method for method, _ in graph.requests} == {"GET"}
