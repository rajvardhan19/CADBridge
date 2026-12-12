"""Stateless MCP dispatch with request-local services and identity-isolated caches."""
from __future__ import annotations

import asyncio
import hashlib
import json
from functools import partial

from starlette.responses import JSONResponse

from cadbridge.auth import Principal
from cadbridge.cache import DiskCache
from cadbridge.cad.converter import build_converter
from cadbridge.config import Settings
from cadbridge.connections import ConnectionStore
from cadbridge.errors import CADBridgeError, ProviderNotConfiguredError
from cadbridge.providers._http import AccessToken
from cadbridge.providers.gdrive import GoogleDriveProvider
from cadbridge.providers.onedrive import OneDriveProvider
from cadbridge.service import DrawingService


def user_service(settings: Settings, store: ConnectionStore, principal: Principal, *, converter=None) -> DrawingService:
    if principal.auth_type != 'oauth':
        raise ProviderNotConfiguredError('An individual OAuth sign-in is required.')
    connections = store.read(principal.id)
    if not connections:
        raise ProviderNotConfiguredError("No cloud account is connected for this user. Open the server's /account page to sign in and connect a folder.")
    providers = {}
    for name, connection in connections.items():
        token = AccessToken(partial(store.refresh, principal.id, name, connection))
        common = dict(access_token=token, max_file_bytes=settings.max_file_size_bytes,
                      scan_limit=settings.list_scan_limit, timeout=settings.http_timeout_seconds,
                      folder_cache_ttl=0)
        if name == 'gdrive':
            providers[name] = GoogleDriveProvider(root_folder_id=connection.root, **common)
        else:
            providers[name] = OneDriveProvider(drive_id=connection.drive_id, root_folder=connection.root, **common)
    # Scope changes must not reuse files from a previously selected account or folder.
    targets = {name: [c.connection_id, c.client_id, c.root, c.drive_id, c.tenant] for name, c in connections.items()}
    namespace = hashlib.sha256(json.dumps(targets, sort_keys=True).encode()).hexdigest()
    cache = DiskCache(settings.cache_dir / principal.id / namespace, settings.cache_max_bytes)
    converter = converter or build_converter(settings.dwg_converter, oda_path=settings.oda_converter_path,
                                oda_output_version=settings.oda_output_version,
                                libredwg_path=settings.libredwg_dwg2dxf_path,
                                timeout=settings.converter_timeout_seconds,
                                concurrency=settings.converter_concurrency)
    return DrawingService(providers=providers, converter=converter, cache=cache,
                          max_file_bytes=settings.max_file_size_bytes,
                          parsed_cache_entries=settings.parsed_cache_entries,
                          list_cache_ttl=0, default_provider=next(iter(providers)))


async def connection_status(service: DrawingService, timeout: float = 15) -> dict:
    async def check(name, provider):
        try:
            # Direct, uncached listing proves current credentials and root access.
            async def probe():
                await provider.check_access()
                return await provider.list_files(recursive=False)
            result = await asyncio.wait_for(probe(), timeout)
            return name, {'status': 'ok', 'drawing_count_at_root': len(result.files),
                          'scan_truncated': result.truncated}
        except Exception:
            # Never return upstream exception strings, credentials, or other users' paths.
            return name, {'status': 'error', 'message': 'Cannot read the selected folder. Check sign-in, folder access, and network connectivity.'}
    checks = dict(await asyncio.gather(*(check(n, p) for n, p in service.providers.items())))
    return {'status': 'ok' if all(c['status'] == 'ok' for c in checks.values()) else 'degraded',
            'providers': checks, 'dwg_converter': service.converter.name}


class UserMCPApp:
    def __init__(self, settings: Settings, store: ConnectionStore):
        self.settings, self.store = settings, store
        self.converter = build_converter(settings.dwg_converter, oda_path=settings.oda_converter_path,
                                        oda_output_version=settings.oda_output_version,
                                        libredwg_path=settings.libredwg_dwg2dxf_path,
                                        timeout=settings.converter_timeout_seconds,
                                        concurrency=settings.converter_concurrency)

    async def __call__(self, scope, receive, send):
        from cadbridge.server import build_mcp, transport_app
        principal = scope.get('state', {}).get('principal')
        if not isinstance(principal, Principal) or principal.auth_type != 'oauth':
            await JSONResponse({'error': 'unauthorized'}, status_code=401)(scope, receive, send)
            return
        try:
            service = user_service(self.settings, self.store, principal, converter=self.converter)
        except CADBridgeError as exc:
            await JSONResponse({'error': exc.code, 'message': exc.message}, status_code=409,
                               headers={'cache-control': 'no-store'})(scope, receive, send)
            return
        try:
            server = build_mcp(self.settings, service)
            app = transport_app(server, self.settings)
            async with server.session_manager.run():
                await app(scope, receive, send)
        finally:
            await service.aclose()
