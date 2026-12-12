from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from cadbridge.config import Settings
from cadbridge.samples import write_samples
from cadbridge.server import build_mcp, build_service

TOKEN = "test-token-" + "x" * 40


@pytest.fixture
def anyio_backend() -> str:
    # Async tests run under anyio (module-level `pytestmark = pytest.mark.anyio`), so async
    # fixtures share the test's task -- required by the MCP client's cancel scopes.
    return "asyncio"


@pytest.fixture(scope="session")
def _sample_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("sample-template")
    write_samples(root)
    return root


@pytest.fixture
def sample_root(tmp_path: Path, _sample_template: Path) -> Path:
    """A fresh copy of the sample drawings, with a file *outside* the root to try to reach."""
    root = tmp_path / "root"
    shutil.copytree(_sample_template, root)
    shutil.copy(root / "plans" / "Level-2.dxf", tmp_path / "outside.dxf")
    return root


def make_settings(tmp_path: Path, root: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "cadbridge_api_token": TOKEN,
        "local_root": root,
        "cache_dir": tmp_path / "cache",
        "rate_limit_per_minute": 0,
        "list_cache_ttl_seconds": 0,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings(tmp_path: Path, sample_root: Path) -> Settings:
    return make_settings(tmp_path, sample_root)


@pytest.fixture
def service(settings: Settings):
    return build_service(settings)


@pytest.fixture
async def client(settings: Settings, service):
    async with Client(build_mcp(settings, service)) as c:
        yield c


async def call(client: Client, name: str, args: dict[str, Any] | None = None):
    """Call a tool; return (result, parsed JSON of the first text block or None)."""
    result = await client.call_tool(name, args or {})
    text = next((c.text for c in result.content if c.type == "text"), None)
    data = None
    if not result.is_error and text is not None:
        data = json.loads(text)
    return result, data


def error_text(result) -> str:
    assert result.is_error, "expected an error result"
    return result.content[0].text
