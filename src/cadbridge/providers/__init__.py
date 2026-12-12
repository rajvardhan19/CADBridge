"""Storage providers and the factory that builds the configured ones."""

from __future__ import annotations

from cadbridge.config import Settings
from cadbridge.providers.base import CAD_EXTENSIONS, FileInfo, ListResult, StorageProvider

__all__ = ["CAD_EXTENSIONS", "FileInfo", "ListResult", "StorageProvider", "build_providers"]


def build_providers(settings: Settings) -> dict[str, StorageProvider]:
    """Instantiate every provider whose settings are complete, default provider first."""
    enabled = settings.enabled_providers()
    order = [settings.default_provider] + [p for p in enabled if p != settings.default_provider]
    providers: dict[str, StorageProvider] = {}
    for name in order:
        if name not in enabled:
            continue
        if name == "local":
            from cadbridge.providers.local import LocalProvider

            assert settings.local_root is not None
            providers[name] = LocalProvider(
                settings.local_root,
                max_file_bytes=settings.max_file_size_bytes,
                scan_limit=settings.list_scan_limit,
            )
        elif name == "onedrive":
            from cadbridge.providers.onedrive import OneDriveProvider

            assert settings.ms_client_secret is not None
            providers[name] = OneDriveProvider(
                tenant_id=settings.ms_tenant_id or "",
                client_id=settings.ms_client_id or "",
                client_secret=settings.ms_client_secret.get_secret_value(),
                drive_id=settings.onedrive_drive_id,
                site_id=settings.onedrive_site_id,
                root_folder=settings.onedrive_root_folder,
                graph_base_url=settings.ms_graph_base_url,
                authority_host=settings.ms_authority_host,
                max_file_bytes=settings.max_file_size_bytes,
                scan_limit=settings.list_scan_limit,
                timeout=settings.http_timeout_seconds,
            )
        elif name == "gdrive":
            from cadbridge.providers.gdrive import GoogleDriveProvider, load_service_account

            assert settings.google_service_account_json is not None
            providers[name] = GoogleDriveProvider(
                service_account=load_service_account(settings.google_service_account_json.get_secret_value()),
                root_folder_id=settings.gdrive_root_folder_id or "",
                max_file_bytes=settings.max_file_size_bytes,
                scan_limit=settings.list_scan_limit,
                timeout=settings.http_timeout_seconds,
            )
    return providers
