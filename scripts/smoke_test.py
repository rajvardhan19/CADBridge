#!/usr/bin/env python3
"""End-to-end smoke test for CADBridge over real HTTP (streamable HTTP MCP transport).

Default mode generates sample drawings in a temporary folder, starts
`python -m cadbridge.server` on a free local port with the local provider, and calls
every tool through an MCP client, plus auth and error checks.

Against a running server (local, Docker, or a deployment):

    python scripts/smoke_test.py --url https://cadbridge.example.com/mcp --token "$CADBRIDGE_API_TOKEN"
    python scripts/smoke_test.py --url http://localhost:8000/mcp --token ... --provider onedrive --file-id <id>

Exit code 0 means every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

EXPECTED_TOOLS = {
    "list_drawings",
    "get_drawing_summary",
    "list_layers",
    "extract_text",
    "list_blocks",
    "get_entities",
    "get_dimensions",
    "render_preview",
}


class Checks:
    def __init__(self) -> None:
        self.failures = 0
        self.count = 0

    def record(self, name: str, ok: bool, detail: str = "") -> bool:
        self.count += 1
        if not ok:
            self.failures += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' - ' + detail) if detail else ''}", flush=True)
        return ok


def http_status(url: str, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None) -> int:
    request = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_local_server(workdir: Path, token: str) -> tuple[subprocess.Popen, str, Path]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from cadbridge.samples import write_samples

    drawings = workdir / "drawings"
    write_samples(drawings)
    port = free_port()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CADBRIDGE_", "MS_", "ONEDRIVE_", "GOOGLE_", "GDRIVE_", "LOCAL_", "DWG_"))
    }
    env.update(
        {
            "CADBRIDGE_API_TOKEN": token,
            "LOCAL_ROOT": str(drawings),
            "DEFAULT_PROVIDER": "local",
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "CACHE_DIR": str(workdir / "cache"),
            "DWG_CONVERTER": "none",
            "LOG_LEVEL": "INFO",
            "RATE_LIMIT_PER_MINUTE": "0",
        }
    )
    log_path = workdir / "server.log"
    log = open(log_path, "w")  # noqa: SIM115 - closed when the process exits
    process = subprocess.Popen(
        [sys.executable, "-m", "cadbridge.server"], cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        if process.poll() is not None:
            break
        try:
            if http_status(base + "/healthz") == 200:
                return process, base + "/mcp", log_path
        except OSError:
            pass
        time.sleep(0.2)
    process.terminate()
    raise SystemExit(f"Server did not start. Log:\n{log_path.read_text()}")


def root_cause(exc: BaseException) -> BaseException:
    """Unwrap anyio/asyncio exception groups to the first real error."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def payload(result: Any) -> dict[str, Any] | None:
    for block in result.content:
        if block.type == "text":
            try:
                return json.loads(block.text)
            except json.JSONDecodeError:
                return None
    return None


async def run_tool_checks(url: str, token: str, checks: Checks, provider: str | None, file_id: str | None,
                          local_mode: bool, mode: str) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(60, read=300)) as http:
        async with Client(streamable_http_client(url, http_client=http), mode=mode) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            checks.record(f"[{mode}] tools/list returns the 8 tools", set(tools) == EXPECTED_TOOLS, str(sorted(tools)))
            checks.record(
                f"[{mode}] every tool is annotated read-only",
                all(t.annotations and t.annotations.read_only_hint and not t.annotations.destructive_hint
                    for t in tools.values()),
            )
            if mode != "legacy":
                return  # the full tool run happens once, over the legacy handshake Claude uses today

            base_args: dict[str, Any] = {"provider": provider} if provider else {}

            result = await client.call_tool("list_drawings", {**base_args, "recursive": True})
            data = payload(result)
            ok = not result.is_error and data is not None and data["total"] >= 1
            checks.record("list_drawings finds drawings", ok, f"total={data and data.get('total')}")
            if not ok:
                return
            if file_id is None:
                names = {item["name"]: item["id"] for item in data["items"]}
                file_id = names.get("Site-Plan-A.dxf") or next(
                    (i["id"] for i in data["items"] if i["format"] == "dxf"), data["items"][0]["id"]
                )
            print(f"  using file_id={file_id}")
            args = {**base_args, "file_id": file_id}

            expectations = {
                "get_drawing_summary": (args, lambda d: "dxf_version" in d and "entity_counts" in d),
                "list_layers": (args, lambda d: d["total"] >= 1 and "on" in d["items"][0]),
                "extract_text": (args, lambda d: "total" in d),
                "list_blocks": (args, lambda d: "total" in d),
                "get_entities": ({**args, "limit": 5}, lambda d: d["returned"] <= 5),
                "get_dimensions": (args, lambda d: "units" in d),
            }
            for name, (tool_args, check) in expectations.items():
                result = await client.call_tool(name, tool_args)
                data = payload(result)
                ok = not result.is_error and data is not None and check(data)
                detail = "" if ok else (result.content[0].text[:300] if result.content else "no content")
                checks.record(name, ok, detail)

            result = await client.call_tool("render_preview", {**args, "max_size": 600})
            image = next((c for c in result.content if c.type == "image"), None)
            png = base64.b64decode(image.data) if image else b""
            checks.record(
                "render_preview returns a PNG",
                not result.is_error and png.startswith(b"\x89PNG") and max(
                    int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) <= 600,
            )

            result = await client.call_tool("get_drawing_summary", {**base_args, "file_id": "../../etc/passwd"})
            checks.record(
                "path traversal is refused",
                result.is_error and "File not found" in result.content[0].text,
            )

            if local_mode:
                result = await client.call_tool("get_entities", {"file_id": "Grid-Many.dxf"})
                data = payload(result)
                checks.record(
                    "pagination (200 of 451, has_more)",
                    data is not None and data["returned"] == 200 and data["has_more"] and data["next_offset"] == 200,
                )
                result = await client.call_tool("list_blocks", {"file_id": "Site-Plan-A.dxf"})
                data = payload(result) or {}
                doors = next((b for b in data.get("items", []) if b["name"] == "DOOR"), {})
                checks.record("list_blocks counts inserts (DOOR x3)", doors.get("insert_count") == 3)
                result = await client.call_tool("get_drawing_summary", {"file_id": "Old-Survey.dwg"})
                checks.record(
                    "DWG without converter gives a friendly error",
                    result.is_error and "DXF" in result.content[0].text,
                )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="MCP endpoint of a running server, ending in /mcp")
    parser.add_argument("--token", default=os.environ.get("CADBRIDGE_API_TOKEN"), help="bearer token")
    parser.add_argument("--provider", help="provider to test (default: the server's default)")
    parser.add_argument("--file-id", help="drawing to use (default: first drawing found)")
    args = parser.parse_args()

    checks = Checks()
    process = None
    tmp = None
    log_path = None
    local_mode = args.url is None
    if local_mode:
        tmp = tempfile.TemporaryDirectory(prefix="cadbridge-smoke-")
        token = secrets.token_urlsafe(48)
        print("Starting a local CADBridge server with sample drawings...")
        process, url, log_path = start_local_server(Path(tmp.name), token)
    else:
        if not args.token:
            parser.error("--token (or CADBRIDGE_API_TOKEN) is required with --url")
        url, token = args.url.rstrip("/"), args.token
    base = url[: -len("/mcp")] if url.endswith("/mcp") else url
    print(f"Testing {url}")

    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        mcp_headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
        checks.record("GET /healthz is 200", http_status(base + "/healthz") == 200)
        checks.record("request without token is rejected (401)", http_status(url, "POST", mcp_headers, body) == 401)
        checks.record(
            "request with a wrong token is rejected (401)",
            http_status(url, "POST", {**mcp_headers, "authorization": "Bearer wrong-" + "x" * 40}, body) == 401,
        )
        for mode in ("legacy", "auto"):
            try:
                asyncio.run(run_tool_checks(url, token, checks, args.provider, args.file_id, local_mode, mode))
            except Exception as exc:  # report and keep going
                cause = root_cause(exc)
                checks.record(f"[{mode}] MCP session", False, f"{type(cause).__name__}: {cause}")
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        if checks.failures and log_path is not None:
            print("\nServer log (tail):\n" + "\n".join(log_path.read_text().splitlines()[-30:]))
        if tmp is not None:
            tmp.cleanup()

    print(f"\n{checks.count - checks.failures}/{checks.count} checks passed.")
    return 1 if checks.failures else 0


if __name__ == "__main__":
    sys.exit(main())
