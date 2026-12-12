"""Google Drive provider against a fake Drive v3 API (mocked HTTP)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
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
from cadbridge.providers.gdrive import FOLDER_MIME, SCOPE, SHORTCUT_MIME, GoogleDriveProvider, load_service_account
from cadbridge.server import build_mcp
from cadbridge.service import DrawingService
from tests.conftest import call, error_text

pytestmark = pytest.mark.anyio

ROOT = "rootFolder123"
DXF_MIME = "application/octet-stream"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
PUBLIC_PEM = _KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
).decode()
SA = {
    "type": "service_account",
    "client_email": "cadbridge@example-project.iam.gserviceaccount.com",
    "private_key": PRIVATE_PEM,
    "private_key_id": "kid-1",
    "token_uri": "https://oauth2.googleapis.com/token",
}


class FakeDrive:
    def __init__(self, dxf: bytes) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.content: dict[str, bytes] = {}
        self.requests: list[dict[str, Any]] = []
        self.token_calls = 0
        self.token_status = 200
        self.queued: list[httpx.Response] = []
        self.page_size = 2
        self.add("MYDRIVE", "My Drive", None, FOLDER_MIME)
        self.add("PROJ", "Projects", "MYDRIVE", FOLDER_MIME)
        self.add(ROOT, "Drawings", "PROJ", FOLDER_MIME)
        self.add("fa", "A.dxf", ROOT, DXF_MIME, dxf)
        self.add("fb", "B.DWG", ROOT, DXF_MIME, b"AC1032" + b"\x00" * 10)
        self.add("fdoc", "Spec.dxf", ROOT, "application/vnd.google-apps.document")
        self.add("fsc", "Link.dxf", ROOT, SHORTCUT_MIME)
        self.add("fpdf", "notes.pdf", ROOT, "application/pdf", b"%PDF")
        self.add("ftr", "Trashed.dxf", ROOT, DXF_MIME, dxf, trashed=True)
        self.add("SUB", "Sub", ROOT, FOLDER_MIME)
        self.add("fc", "C.dxf", "SUB", DXF_MIME, dxf)
        self.add("OBR", "O'Brien", ROOT, FOLDER_MIME)
        self.add("fq", "q.dxf", "OBR", DXF_MIME, dxf)
        self.add("fs", "Secret.dxf", "PROJ", DXF_MIME, dxf)
        self.add("fother", "Orphan.dxf", None, DXF_MIME, dxf)
        self.add("fmulti", "Multi.dxf", "PROJ", DXF_MIME, dxf, extra_parents=[ROOT])

    def add(self, fid: str, name: str, parent: str | None, mime: str, data: bytes | None = None, *,
            trashed: bool = False, extra_parents: list[str] | None = None) -> None:
        item: dict[str, Any] = {
            "id": fid,
            "name": name,
            "mimeType": mime,
            "modifiedTime": "2026-04-02T08:00:00.000Z",
            "trashed": trashed,
            "parents": ([parent] if parent else []) + (extra_parents or []),
        }
        if data is not None:
            item["size"] = str(len(data))
            item["md5Checksum"] = f"md5-{fid}"
            self.content[fid] = data
        self.files[fid] = item

    def _query(self, q: str) -> list[dict[str, Any]]:
        m = re.fullmatch(r"'([A-Za-z0-9_-]+)' in parents and trashed = false", q)
        if m:
            return [f for f in self.files.values() if m.group(1) in f["parents"] and not f["trashed"]]
        m = re.fullmatch(
            r"'([A-Za-z0-9_-]+)' in parents and name = '((?:[^'\\]|\\.)*)' and mimeType = '([^']+)' and trashed = false",
            q,
        )
        if m:
            name = re.sub(r"\\(.)", r"\1", m.group(2))
            return [f for f in self.files.values()
                    if m.group(1) in f["parents"] and f["name"] == name and f["mimeType"] == m.group(3)]
        raise AssertionError(f"unexpected query: {q}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "oauth2.googleapis.com":
            self.token_calls += 1
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            claims = jwt.decode(form["assertion"][0], PUBLIC_PEM, algorithms=["RS256"],
                                audience="https://oauth2.googleapis.com/token")
            assert claims["iss"] == SA["client_email"] and claims["scope"] == SCOPE
            assert jwt.get_unverified_header(form["assertion"][0])["kid"] == "kid-1"
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": f"gtok{self.token_calls}", "expires_in": 3600})

        assert url.host == "www.googleapis.com" and request.headers["authorization"].startswith("Bearer gtok")
        params = dict(url.params)
        self.requests.append({"path": url.path, "method": request.method, **params})
        assert params.get("supportsAllDrives") == "true"
        if self.queued:
            return self.queued.pop(0)
        if url.path == "/drive/v3/files":
            assert params["includeItemsFromAllDrives"] == "true"
            matches = sorted(self._query(params["q"]), key=lambda f: f["name"])
            start = int(params.get("pageToken", "0"))
            body: dict[str, Any] = {"files": matches[start:start + self.page_size]}
            if start + self.page_size < len(matches):
                body["nextPageToken"] = str(start + self.page_size)
            return httpx.Response(200, json=body)
        fid = url.path.removeprefix("/drive/v3/files/")
        if fid not in self.files:
            return httpx.Response(404, json={"error": {"code": 404, "errors": [{"reason": "notFound"}]}})
        if params.get("alt") == "media":
            return httpx.Response(200, content=self.content[fid])
        return httpx.Response(200, json=self.files[fid])


@pytest.fixture
def drive(sample_root: Path) -> FakeDrive:
    return FakeDrive((sample_root / "plans" / "Level-2.dxf").read_bytes())


def make_provider(drive: FakeDrive, **overrides: Any) -> GoogleDriveProvider:
    async def no_sleep(_: float) -> None:
        return None

    kwargs: dict[str, Any] = dict(
        service_account=load_service_account(json.dumps(SA)),
        root_folder_id=ROOT,
        max_file_bytes=10 * 1024 * 1024,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(drive.handle)),
        sleep=no_sleep,
    )
    kwargs.update(overrides)
    return GoogleDriveProvider(**kwargs)


async def test_lists_only_real_cad_files(drive: FakeDrive) -> None:
    result = await make_provider(drive).list_files()
    assert sorted(f.path for f in result.files) == ["A.dxf", "B.DWG", "Multi.dxf"]
    info = next(f for f in result.files if f.id == "fa")
    assert info.size == len(drive.content["fa"]) and info.modified_time.year == 2026
    assert "md5-fa" in info.version


async def test_recursive_listing_and_paging(drive: FakeDrive) -> None:
    result = await make_provider(drive).list_files(recursive=True)
    assert sorted(f.path for f in result.files) == ["A.dxf", "B.DWG", "Multi.dxf", "O'Brien/q.dxf", "Sub/C.dxf"]
    root_pages = [r for r in drive.requests if r.get("q", "").startswith(f"'{ROOT}' in parents") and "name =" not in r["q"]]
    assert len(root_pages) >= 4  # 9 children, page size 2


async def test_subfolder_lookup_escapes_names(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    assert [f.path for f in (await provider.list_files("O'Brien")).files] == ["O'Brien/q.dxf"]
    assert [f.path for f in (await provider.list_files("Sub")).files] == ["Sub/C.dxf"]
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("Missing")
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("../Projects")
    # An injection attempt is just a folder name that does not exist.
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("x' or name contains '")


async def test_metadata_ancestry_and_cache(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    assert (await provider.get_metadata("fc")).path == "Sub/C.dxf"
    sub_lookups = len([r for r in drive.requests if r["path"].endswith("/files/SUB")])
    assert (await provider.get_metadata("fc")).path == "Sub/C.dxf"
    assert len([r for r in drive.requests if r["path"].endswith("/files/SUB")]) == sub_lookups
    assert (await provider.get_metadata("fmulti")).path == "Multi.dxf"  # second parent is inside the root


@pytest.mark.parametrize("file_id", ["fs", "fother", "PROJ", "MYDRIVE", "nope", "ftr"])
async def test_outside_or_trashed_is_not_found(drive: FakeDrive, file_id: str) -> None:
    provider = make_provider(drive)
    with pytest.raises(NotFoundError):
        await provider.get_metadata(file_id)
    with pytest.raises(NotFoundError):
        await provider.download(file_id)
    assert not any(r.get("alt") == "media" for r in drive.requests)


@pytest.mark.parametrize(
    "file_id", ["../fs", "fa/../fs", "fs' or 'a'='a", "fa?alt=media", "", "fa%2F..", "a b", "x" * 300, "fa\n"]
)
async def test_crafted_ids_never_reach_drive(drive: FakeDrive, file_id: str) -> None:
    provider = make_provider(drive)
    with pytest.raises(NotFoundError):
        await provider.get_metadata(file_id)
    assert drive.requests == []


async def test_unsupported_items(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    with pytest.raises(UnsupportedFileError, match="shortcut"):
        await provider.get_metadata("fsc")
    with pytest.raises(UnsupportedFileError):
        await provider.get_metadata("fdoc")
    with pytest.raises(UnsupportedFileError):
        await provider.get_metadata("fpdf")
    with pytest.raises(NotFoundError, match="folder"):
        await provider.get_metadata("SUB")


async def test_download_and_limits(drive: FakeDrive) -> None:
    assert await make_provider(drive).download("fa") == drive.content["fa"]
    with pytest.raises(FileTooLargeError):
        await make_provider(drive, max_file_bytes=10).download("fa")
    drive.files["fa"]["size"] = "5"  # understated size: the stream is still capped
    with pytest.raises(FileTooLargeError):
        await make_provider(drive, max_file_bytes=10).download("fa")


async def test_rate_limit_403_is_retried(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    drive.queued = [
        httpx.Response(403, json={"error": {"code": 403, "errors": [{"reason": "userRateLimitExceeded"}]}}),
        httpx.Response(429, headers={"Retry-After": "0"}),
    ]
    assert (await provider.get_metadata("fa")).name == "A.dxf"


async def test_download_disabled_by_owner(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    await provider.get_metadata("fa")
    original = drive.handle

    def blocked(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("alt") == "media":
            return httpx.Response(403, json={"error": {"errors": [{"reason": "cannotDownloadFile"}]}})
        return original(request)

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(blocked))
    with pytest.raises(UpstreamError, match="does not allow this file to be downloaded"):
        await provider.download("fa")


async def test_token_failure(drive: FakeDrive) -> None:
    drive.token_status = 400
    with pytest.raises(UpstreamError) as info:
        await make_provider(drive).list_files()
    assert "invalid_grant" in info.value.message and "BEGIN PRIVATE KEY" not in info.value.message


def test_load_service_account_from_file_and_errors(tmp_path: Path) -> None:
    key_file = tmp_path / "sa.json"
    key_file.write_text(json.dumps(SA))
    assert load_service_account(str(key_file))["client_email"] == SA["client_email"]
    with pytest.raises(ConfigError, match="cannot read"):
        load_service_account(str(tmp_path / "missing.json"))
    with pytest.raises(ConfigError, match="not a valid JSON"):
        load_service_account("{not json")
    with pytest.raises(ConfigError, match="service_account"):
        load_service_account(json.dumps({**SA, "type": "authorized_user"}))
    with pytest.raises(ConfigError, match="token_uri"):
        load_service_account(json.dumps({**SA, "token_uri": "https://attacker.example/token"}))
    with pytest.raises(ConfigError, match="private_key") as info:
        load_service_account(json.dumps({**SA, "private_key": "-----BEGIN PRIVATE KEY-----\nnope\n"}))
    assert "nope" not in info.value.message


def test_bad_root_folder_id(drive: FakeDrive) -> None:
    with pytest.raises(ConfigError):
        make_provider(drive, root_folder_id="abc' or '1'='1")


async def test_tools_end_to_end_with_mocked_drive(drive: FakeDrive, tmp_path: Path) -> None:
    service = DrawingService(
        providers={"gdrive": make_provider(drive)},
        converter=NoConverter(),
        cache=DiskCache(tmp_path / "cache", 10**8),
        max_file_bytes=10**8,
        default_provider="gdrive",
    )
    settings = Settings(_env_file=None, cadbridge_api_token="t" * 40, default_provider="gdrive")
    async with Client(build_mcp(settings, service)) as client:
        _, data = await call(client, "list_drawings", {"recursive": True})
        assert data["provider"] == "gdrive" and data["total"] == 5
        result, data = await call(client, "list_layers", {"file_id": "fc"})
        assert not result.is_error and data["file"]["path"] == "Sub/C.dxf"
        result, _ = await call(client, "get_entities", {"file_id": "fs"})
        assert "File not found" in error_text(result)


async def test_only_reads_are_sent_to_drive(drive: FakeDrive) -> None:
    provider = make_provider(drive)
    await provider.list_files(recursive=True)
    await provider.get_metadata("fc")
    await provider.download("fa")
    assert drive.requests and {r["method"] for r in drive.requests} == {"GET"}
