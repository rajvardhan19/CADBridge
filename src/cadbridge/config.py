"""Configuration, read only from environment variables (and an optional .env file).

Secrets are held as `SecretStr`, so they never appear in reprs, logs or tracebacks.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from cadbridge.errors import ConfigError

ProviderName = Literal["local", "onedrive", "gdrive"]
ALL_PROVIDERS: tuple[str, ...] = ("local", "onedrive", "gdrive")
MIN_TOKEN_LENGTH = 32
_GDRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def _default_cache_dir() -> Path:
    return Path(tempfile.gettempdir()) / "cadbridge-cache"


def _split_csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    auth_mode: Literal["static", "oauth"] = "static"
    oauth_issuer: str | None = None
    oauth_audience: str | None = None
    oauth_jwks_url: str | None = None
    oauth_required_scope: str = "cadbridge:read"
    oauth_client_id: str | None = None
    oauth_client_secret: SecretStr | None = None
    oauth_authorization_endpoint: str | None = None
    oauth_token_endpoint: str | None = None
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: SecretStr | None = None
    microsoft_oauth_client_id: str | None = None
    microsoft_oauth_client_secret: SecretStr | None = None
    microsoft_oauth_tenant: str = "common"
    connections_dir: Path | None = None
    connections_encryption_key: SecretStr | None = None

    # --- Server -------------------------------------------------------------
    cadbridge_api_token: SecretStr | None = Field(
        default=None,
        description="Bearer token(s) clients must send. Comma-separate two tokens to rotate without downtime.",
    )
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    mcp_stateless: bool = True
    cors_allow_origins: str = ""
    allowed_hosts: str = ""
    forwarded_allow_ips: str = "127.0.0.1"
    rate_limit_per_minute: int = Field(default=120, ge=0)
    rate_limit_burst: int = Field(default=30, ge=1)
    max_request_body_kb: int = Field(default=1024, ge=16)
    response_max_chars: int = Field(default=100_000, ge=5_000)

    # --- Providers ----------------------------------------------------------
    default_provider: ProviderName = "local"

    local_root: Path | None = None

    ms_tenant_id: str | None = None
    ms_client_id: str | None = None
    ms_client_secret: SecretStr | None = None
    onedrive_drive_id: str | None = None
    onedrive_site_id: str | None = None
    onedrive_root_folder: str = "/"
    ms_graph_base_url: str = "https://graph.microsoft.com/v1.0"
    ms_authority_host: str = "https://login.microsoftonline.com"

    google_service_account_json: SecretStr | None = Field(
        default=None, description="Path to the service-account key file (or the JSON itself)."
    )
    gdrive_root_folder_id: str | None = None

    http_timeout_seconds: float = Field(default=60.0, gt=0)
    list_scan_limit: int = Field(default=10_000, ge=1)
    list_cache_ttl_seconds: float = Field(default=30.0, ge=0)

    # --- DWG conversion -----------------------------------------------------
    dwg_converter: Literal["oda", "libredwg", "none"] = "none"
    oda_converter_path: str = "ODAFileConverter"
    oda_output_version: str = "ACAD2018"
    libredwg_dwg2dxf_path: str = "dwg2dxf"
    converter_timeout_seconds: float = Field(default=120.0, gt=0)
    converter_concurrency: int = Field(default=2, ge=1)

    # --- Limits and caching -------------------------------------------------
    max_file_size_mb: float = Field(default=100.0, gt=0)
    cache_dir: Path = Field(default_factory=_default_cache_dir)
    cache_max_mb: float = Field(default=2048.0, gt=0)
    parsed_cache_entries: int = Field(default=4, ge=1)
    render_max_entities: int = Field(default=250_000, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _blank_means_unset(cls, data: Any) -> Any:
        # `.env.example` ships with empty values (FOO=); treat them as "not set" so defaults apply.
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not (isinstance(v, str) and v.strip() == "")}
        return data

    # --- Derived values -------------------------------------------------------
    @property
    def api_tokens(self) -> list[str]:
        if self.cadbridge_api_token is None:
            return []
        return _split_csv(self.cadbridge_api_token.get_secret_value())

    @property
    def max_file_size_bytes(self) -> int:
        return int(self.max_file_size_mb * 1024 * 1024)

    @property
    def cache_max_bytes(self) -> int:
        return int(self.cache_max_mb * 1024 * 1024)

    @property
    def cors_origins(self) -> list[str]:
        return _split_csv(self.cors_allow_origins)

    @property
    def allowed_host_list(self) -> list[str]:
        return _split_csv(self.allowed_hosts)

    def provider_problems(self) -> dict[str, str | None]:
        """Map each provider to None (enabled) or the reason it is disabled."""
        problems: dict[str, str | None] = {}

        problems["local"] = None if self.local_root else "LOCAL_ROOT is not set"

        missing = [
            env
            for env, value in (
                ("MS_TENANT_ID", self.ms_tenant_id),
                ("MS_CLIENT_ID", self.ms_client_id),
                ("MS_CLIENT_SECRET", self.ms_client_secret),
            )
            if not value
        ]
        if not (self.onedrive_drive_id or self.onedrive_site_id):
            missing.append("ONEDRIVE_DRIVE_ID (or ONEDRIVE_SITE_ID)")
        problems["onedrive"] = f"missing {', '.join(missing)}" if missing else None

        missing = [
            env
            for env, value in (
                ("GOOGLE_SERVICE_ACCOUNT_JSON", self.google_service_account_json),
                ("GDRIVE_ROOT_FOLDER_ID", self.gdrive_root_folder_id),
            )
            if not value
        ]
        problems["gdrive"] = f"missing {', '.join(missing)}" if missing else None
        return problems

    def enabled_providers(self) -> list[str]:
        return [name for name, problem in self.provider_problems().items() if problem is None]

    def validate_for_serving(self) -> list[str]:
        """Fail fast on fatal misconfiguration; return non-fatal warnings."""
        errors: list[str] = []
        warnings: list[str] = []

        if self.auth_mode == "oauth":
            from urllib.parse import urlsplit
            for name in ("oauth_issuer", "oauth_audience", "oauth_jwks_url"):
                value = getattr(self, name) or ""
                url = urlsplit(value)
                if (url.scheme != "https" or not url.hostname or url.username or url.password
                        or url.query or url.fragment or any(c.isspace() for c in value)
                        or '"' in value):
                    errors.append(f"{name.upper()} must be a fixed HTTPS URL without credentials, query or fragment.")
            if self.oauth_audience and urlsplit(self.oauth_audience).path != "/mcp":
                errors.append("OAUTH_AUDIENCE must be the public /mcp endpoint URL.")
            if not re.fullmatch(r"[A-Za-z0-9:_./-]+", self.oauth_required_scope):
                errors.append("OAUTH_REQUIRED_SCOPE must be a single OAuth scope.")
            portal = [self.oauth_client_id, self.oauth_authorization_endpoint, self.oauth_token_endpoint]
            if any(portal) and not all(portal):
                errors.append("Browser sign-in requires OAUTH_CLIENT_ID, OAUTH_AUTHORIZATION_ENDPOINT, and OAUTH_TOKEN_ENDPOINT.")
            for value in (self.oauth_authorization_endpoint, self.oauth_token_endpoint):
                if value:
                    url = urlsplit(value)
                    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or any(c.isspace() for c in value):
                        errors.append("Browser OAuth endpoints must be fixed HTTPS URLs.")
            if not re.fullmatch(r"[A-Za-z0-9.-]+", self.microsoft_oauth_tenant):
                errors.append("MICROSOFT_OAUTH_TENANT is invalid.")
            if not self.mcp_stateless:
                errors.append("OAuth multi-user mode requires MCP_STATELESS=true.")
            if not self.connections_dir or not self.connections_encryption_key:
                errors.append("OAuth mode requires CONNECTIONS_DIR and CONNECTIONS_ENCRYPTION_KEY.")
            elif self.connections_encryption_key:
                try:
                    from cryptography.fernet import Fernet
                    Fernet(self.connections_encryption_key.get_secret_value().encode())
                except (ValueError, TypeError):
                    errors.append("CONNECTIONS_ENCRYPTION_KEY must be a valid Fernet key.")
            if errors:
                raise ConfigError("Configuration problem:\n  - " + "\n  - ".join(errors))
            return ["OAuth multi-user mode: global storage credentials are ignored."]

        tokens = self.api_tokens
        if not tokens:
            errors.append(
                "CADBRIDGE_API_TOKEN is not set. Generate one with: "
                "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )
        elif any(len(t) < MIN_TOKEN_LENGTH for t in tokens):
            errors.append(f"CADBRIDGE_API_TOKEN must be at least {MIN_TOKEN_LENGTH} characters long.")

        problems = self.provider_problems()
        enabled = [name for name, problem in problems.items() if problem is None]
        if not enabled:
            errors.append("No storage provider is configured. Set LOCAL_ROOT, or the OneDrive or Google Drive settings.")
        elif self.default_provider not in enabled:
            errors.append(
                f"DEFAULT_PROVIDER is '{self.default_provider}', but that provider is not configured "
                f"({problems[self.default_provider]}). Configured providers: {', '.join(enabled)}."
            )

        if self.local_root and not self.local_root.is_dir():
            errors.append(f"LOCAL_ROOT does not exist or is not a folder: {self.local_root}")

        if self.gdrive_root_folder_id and not _GDRIVE_ID_RE.fullmatch(self.gdrive_root_folder_id):
            errors.append("GDRIVE_ROOT_FOLDER_ID does not look like a Google Drive folder id.")

        for name, problem in problems.items():
            partially_set = {
                "onedrive": any([self.ms_tenant_id, self.ms_client_id, self.ms_client_secret, self.onedrive_drive_id]),
                "gdrive": any([self.google_service_account_json, self.gdrive_root_folder_id]),
                "local": False,
            }[name]
            if problem and partially_set:
                warnings.append(f"Provider '{name}' is disabled: {problem}.")

        if self.dwg_converter != "none":
            exe = self.oda_converter_path if self.dwg_converter == "oda" else self.libredwg_dwg2dxf_path
            if shutil.which(exe) is None:
                warnings.append(
                    f"DWG_CONVERTER={self.dwg_converter} but '{exe}' was not found; DWG requests will fail "
                    "until it is installed."
                )
        else:
            warnings.append("DWG_CONVERTER=none: only DXF files can be read.")

        if errors:
            raise ConfigError("Configuration problem:\n  - " + "\n  - ".join(errors))
        return warnings
