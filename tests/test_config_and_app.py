from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client
from starlette.testclient import TestClient

from cadbridge.providers.gdrive import GoogleDriveProvider
from cadbridge.providers.local import LocalProvider
from cadbridge.providers.onedrive import OneDriveProvider
from cadbridge.server import build_mcp, build_service, create_app
from tests.conftest import TOKEN, make_settings
from tests.test_gdrive_provider import SA
from tests.test_http_auth import INIT, MCP_HEADERS

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[1]


def _all_providers(tmp_path: Path, root: Path, **extra):
    return make_settings(
        tmp_path,
        root,
        ms_tenant_id="t",
        ms_client_id="c",
        ms_client_secret="s",
        onedrive_drive_id="b!d",
        onedrive_root_folder="/Projects/Drawings",
        google_service_account_json=json.dumps(SA),
        gdrive_root_folder_id="rootFolder123",
        **extra,
    )


async def test_all_providers_wired_with_default_first(tmp_path: Path, sample_root: Path) -> None:
    settings = _all_providers(tmp_path, sample_root, default_provider="gdrive")
    assert settings.enabled_providers() == ["local", "onedrive", "gdrive"]
    service = build_service(settings)
    assert list(service.providers) == ["gdrive", "local", "onedrive"]
    assert isinstance(service.providers["local"], LocalProvider)
    assert isinstance(service.providers["onedrive"], OneDriveProvider)
    assert isinstance(service.providers["gdrive"], GoogleDriveProvider)
    async with Client(build_mcp(settings, service)) as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "list_layers")
        schema = tool.input_schema["properties"]["provider"]
        assert schema["enum"] == ["gdrive", "local", "onedrive"] and schema["default"] == "gdrive"
    await service.aclose()


def test_partial_provider_config_warns(tmp_path: Path, sample_root: Path) -> None:
    settings = make_settings(tmp_path, sample_root, ms_tenant_id="t")
    warnings = settings.validate_for_serving()
    assert any("Provider 'onedrive' is disabled" in w and "MS_CLIENT_SECRET" in w for w in warnings)
    assert settings.enabled_providers() == ["local"]


def test_missing_converter_binary_warns(tmp_path: Path, sample_root: Path) -> None:
    settings = make_settings(tmp_path, sample_root, dwg_converter="oda", oda_converter_path="no-such-oda-binary")
    assert any("no-such-oda-binary" in w for w in settings.validate_for_serving())


def test_stateful_mode_uses_sessions(tmp_path: Path, sample_root: Path) -> None:
    app = create_app(make_settings(tmp_path, sample_root, mcp_stateless=False))
    with TestClient(app) as client:
        response = client.post(
            "/mcp", content=json.dumps(INIT), headers=dict(MCP_HEADERS, authorization=f"Bearer {TOKEN}")
        )
        assert response.status_code == 200 and response.headers.get("mcp-session-id")


def test_dns_rebinding_protection_opt_in(tmp_path: Path, sample_root: Path) -> None:
    def app():  # each TestClient runs the app's lifespan, which starts the MCP session manager once
        return create_app(make_settings(tmp_path, sample_root, allowed_hosts="cadbridge.example.com"))

    headers = dict(MCP_HEADERS, authorization=f"Bearer {TOKEN}")
    with TestClient(app(), base_url="https://cadbridge.example.com") as client:
        assert client.post("/mcp", content=json.dumps(INIT), headers=headers).status_code == 200
    with TestClient(app(), base_url="https://evil.example") as client:
        assert client.post("/mcp", content=json.dumps(INIT), headers=headers).status_code == 421


def test_http_smoke_script_passes() -> None:
    """Runs scripts/smoke_test.py: real server process, real HTTP, every tool."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "smoke_test.py")], capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "checks passed" in result.stdout and "FAIL" not in result.stdout
