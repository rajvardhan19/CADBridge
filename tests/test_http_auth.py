"""The HTTP layer: bearer auth, rate limiting, request ids, health check, config validation."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from cadbridge.auth import StaticTokenAuthenticator
from cadbridge.errors import ConfigError
from cadbridge.ratelimit import TokenBucketLimiter
from cadbridge.server import create_app
from tests.conftest import TOKEN, make_settings

pytestmark = pytest.mark.anyio

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def _post(client: TestClient, token: str | None = TOKEN, **headers: str):
    h = dict(MCP_HEADERS, **headers)
    if token is not None:
        h["authorization"] = f"Bearer {token}"
    return client.post("/mcp", content=json.dumps(INIT), headers=h)


def _parse_mcp(response) -> dict:
    body = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data_lines = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
        return json.loads(data_lines[-1])
    return json.loads(body)


@pytest.fixture
def app_client(tmp_path: Path, sample_root: Path):
    app = create_app(make_settings(tmp_path, sample_root))
    with TestClient(app) as client:
        yield client


def test_health_is_public(app_client: TestClient) -> None:
    response = app_client.get("/healthz")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer ", "Bearer wrong-token", f"Basic {TOKEN}", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}"],
)
def test_rejects_missing_or_bad_token(app_client: TestClient, authorization: str | None) -> None:
    headers = dict(MCP_HEADERS)
    if authorization is not None:
        headers["authorization"] = authorization
    response = app_client.post("/mcp", content=json.dumps(INIT), headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert response.json()["error"] == "unauthorized"


def test_get_and_delete_also_require_auth(app_client: TestClient) -> None:
    assert app_client.get("/mcp").status_code == 401
    assert app_client.delete("/mcp").status_code == 401
    assert app_client.get("/anything-else").status_code == 401


def test_accepts_valid_token(app_client: TestClient) -> None:
    response = _post(app_client)
    assert response.status_code == 200
    message = _parse_mcp(response)
    assert message["result"]["serverInfo"]["name"] == "CADBridge"
    assert "untrusted" in message["result"]["instructions"]
    assert response.headers["x-request-id"]


def test_scheme_is_case_insensitive(app_client: TestClient) -> None:
    response = app_client.post(
        "/mcp", content=json.dumps(INIT), headers=dict(MCP_HEADERS, authorization=f"bearer {TOKEN}")
    )
    assert response.status_code == 200


def test_request_id_echo_and_sanitising(app_client: TestClient) -> None:
    assert _post(app_client, **{"x-request-id": "req-12345678"}).headers["x-request-id"] == "req-12345678"
    generated = _post(app_client, **{"x-request-id": "bad id with spaces"}).headers["x-request-id"]
    assert generated != "bad id with spaces" and len(generated) == 32


def test_token_rotation_accepts_both(tmp_path: Path, sample_root: Path) -> None:
    second = "second-token-" + "y" * 40
    app = create_app(make_settings(tmp_path, sample_root, cadbridge_api_token=f"{TOKEN},{second}"))
    with TestClient(app) as client:
        assert _post(client, TOKEN).status_code == 200
        assert _post(client, second).status_code == 200
        assert _post(client, "third-" + "z" * 40).status_code == 401


def test_rate_limit_per_token(tmp_path: Path, sample_root: Path) -> None:
    app = create_app(make_settings(tmp_path, sample_root, rate_limit_per_minute=60, rate_limit_burst=2))
    with TestClient(app) as client:
        assert _post(client).status_code == 200
        assert _post(client).status_code == 200
        limited = _post(client)
        assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
        assert client.get("/healthz").status_code == 200  # health checks are never limited


def test_cors_disabled_by_default(app_client: TestClient) -> None:
    response = app_client.options(
        "/mcp", headers={"origin": "https://evil.example", "access-control-request-method": "POST"}
    )
    assert "access-control-allow-origin" not in response.headers


def test_cors_opt_in(tmp_path: Path, sample_root: Path) -> None:
    app = create_app(make_settings(tmp_path, sample_root, cors_allow_origins="https://inspector.example"))
    with TestClient(app) as client:
        response = client.options(
            "/mcp",
            headers={"origin": "https://inspector.example", "access-control-request-method": "POST"},
        )
        assert response.headers["access-control-allow-origin"] == "https://inspector.example"


def test_secrets_never_logged(tmp_path: Path, sample_root: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    app = create_app(make_settings(tmp_path, sample_root))
    with TestClient(app) as client:
        _post(client)
        _post(client, "wrong-" + TOKEN)
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "list_drawings", "arguments": {}}}
        client.post("/mcp", content=json.dumps(call),
                    headers=dict(MCP_HEADERS, authorization=f"Bearer {TOKEN}", **{"mcp-protocol-version": "2025-06-18"}))
    logged = "\n".join(f"{r.getMessage()} {getattr(r, 'fields', '')}" for r in caplog.records)
    assert TOKEN not in logged
    assert "tool_call" in logged or "http_request" in logged


async def test_authenticator_compares_every_token_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    import hmac

    from starlette.datastructures import Headers

    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    auth = StaticTokenAuthenticator(["a" * 40, "b" * 40])
    principal = await auth.authenticate(Headers({"authorization": "Bearer " + "a" * 40}))
    assert principal is not None and principal.auth_type == "static_token"
    assert len(calls) == 2  # no early exit after the first match
    assert all(len(a) == len(b) == 32 for a, b in calls)  # digests, so length never leaks
    assert "a" * 40 not in repr(principal)


def test_rate_limiter_refills() -> None:
    now = [0.0]
    limiter = TokenBucketLimiter(per_minute=60, burst=2, clock=lambda: now[0])
    assert limiter.check("k") == (True, 0)
    assert limiter.check("k") == (True, 0)
    allowed, retry = limiter.check("k")
    assert not allowed and retry == 1
    assert limiter.check("other")[0]  # buckets are per key
    now[0] = 1.0
    assert limiter.check("k")[0]


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"cadbridge_api_token": None}, "CADBRIDGE_API_TOKEN is not set"),
        ({"cadbridge_api_token": "short"}, "at least 32 characters"),
        ({"default_provider": "gdrive"}, "DEFAULT_PROVIDER is 'gdrive'"),
        ({"local_root": Path("/definitely/not/here")}, "LOCAL_ROOT does not exist"),
        ({"local_root": None}, "No storage provider is configured"),
    ],
)
def test_config_validation(tmp_path: Path, sample_root: Path, overrides: dict, message: str) -> None:
    with pytest.raises(ConfigError) as info:
        create_app(make_settings(tmp_path, sample_root, **overrides))
    assert message in info.value.message


def test_blank_env_values_mean_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from cadbridge.config import Settings

    monkeypatch.setenv("MS_TENANT_ID", "")
    monkeypatch.setenv("ONEDRIVE_ROOT_FOLDER", "")
    monkeypatch.setenv("PORT", "9001")
    settings = Settings(_env_file=None)
    assert settings.ms_tenant_id is None and settings.onedrive_root_folder == "/" and settings.port == 9001


def test_secret_settings_are_masked(tmp_path: Path, sample_root: Path) -> None:
    settings = make_settings(tmp_path, sample_root, ms_client_secret="super-secret-value")
    assert "super-secret-value" not in repr(settings) and TOKEN not in repr(settings)
