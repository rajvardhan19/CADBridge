"""Encrypted, per-identity cloud connections for a single server instance.

No connection identifier, credential path, or user id is accepted from MCP tool arguments.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Literal

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from cadbridge.errors import ConfigError, ProviderNotConfiguredError, UpstreamError
from cadbridge.providers._http import json_or_empty

GOOGLE_SCOPE = 'https://www.googleapis.com/auth/drive.readonly'
MICROSOFT_SCOPE = 'https://graph.microsoft.com/Files.Read offline_access'


class Connection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    connection_id: str = Field(default_factory=lambda: secrets.token_hex(16), pattern=r'^[a-f0-9]{32}$')
    provider: Literal['gdrive', 'onedrive']
    client_id: str = Field(min_length=1)
    client_secret: SecretStr | None = None
    refresh_token: SecretStr
    root: str = Field(min_length=1)
    drive_id: str | None = None
    tenant: str = 'common'

    @model_validator(mode='after')
    def validate_target(self):
        if not re.fullmatch(r'[A-Za-z0-9.-]+', self.tenant):
            raise ValueError('Invalid Microsoft tenant')
        if self.provider == 'gdrive' and not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', self.root):
            raise ValueError('Google root must be a folder id')
        if self.provider == 'onedrive':
            from cadbridge.providers.base import split_relative_path
            split_relative_path(self.root, what='root')
        if not self.refresh_token.get_secret_value():
            raise ValueError('Refresh token is required')
        return self

    @property
    def token_url(self):
        if self.provider == 'gdrive':
            return 'https://oauth2.googleapis.com/token'
        return f'https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0/token'

    def serializable(self):
        data = self.model_dump(mode='json')
        data['refresh_token'] = self.refresh_token.get_secret_value()
        if self.client_secret:
            data['client_secret'] = self.client_secret.get_secret_value()
        return data


class ConnectionStore:
    def __init__(self, directory: Path, key: str):
        self.directory = directory.resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cipher = Fernet(key.encode())
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, identity: str):
        return self._locks.setdefault(identity, asyncio.Lock())

    def path(self, identity: str):
        if not re.fullmatch(r'[a-f0-9]{64}', identity):
            raise ConfigError('Invalid connection identity.')
        return self.directory / (identity + '.enc')

    def read(self, identity: str) -> dict[str, Connection]:
        path = self.path(identity)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as file:
                raw = file.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError('Connection file too large')
            payload = json.loads(self.cipher.decrypt(raw))
            if payload['identity'] != identity:
                raise ValueError('Identity mismatch')
            connections = {name: Connection.model_validate(value) for name, value in payload['connections'].items()}
            if any(name != value.provider for name, value in connections.items()):
                raise ValueError('Provider mismatch')
            return connections
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, InvalidToken):
            raise ConfigError('Stored connections could not be opened. Check the encryption key and connection files.') from None

    def write(self, identity: str, connections: dict[str, Connection]):
        path = self.path(identity)
        raw = self.cipher.encrypt(json.dumps({'identity': identity, 'connections': {
            name: value.serializable() for name, value in connections.items()
        }}).encode())
        fd, temp = tempfile.mkstemp(dir=self.directory, prefix='.connection-')
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    async def refresh(self, identity: str, provider: str, expected: Connection,
                      client: httpx.AsyncClient) -> tuple[str, float]:
        async with self.lock(identity):
            connection = self.read(identity).get(provider)
            # A disconnected or reconfigured account must not be used by an in-flight request.
            if connection is None or connection.connection_id != expected.connection_id:
                raise ProviderNotConfiguredError('This account connection changed. Retry or reconnect your account.')
            data = {'grant_type': 'refresh_token', 'client_id': connection.client_id,
                    'refresh_token': connection.refresh_token.get_secret_value()}
            if connection.client_secret:
                data['client_secret'] = connection.client_secret.get_secret_value()
            if provider == 'onedrive':
                data['scope'] = MICROSOFT_SCOPE
            try:
                response = await client.post(connection.token_url, data=data, follow_redirects=False)
            except httpx.TransportError:
                raise UpstreamError('Could not reach account sign-in. Please retry.') from None
            body = json_or_empty(response)
            if response.status_code != 200 or not isinstance(body.get('access_token'), str):
                raise UpstreamError('Account authorization expired or was revoked. Reconnect this cloud account.')
            try:
                ttl = float(body.get('expires_in', 3600))
                if not math.isfinite(ttl) or ttl <= 0 or ttl > 86400:
                    raise ValueError()
            except (TypeError, ValueError):
                raise UpstreamError('Sign-in returned an invalid token lifetime.') from None
            if body.get('refresh_token'):
                connection.refresh_token = SecretStr(body['refresh_token'])
                all_connections = self.read(identity)
                all_connections[provider] = connection
                self.write(identity, all_connections)
            return body['access_token'], ttl
