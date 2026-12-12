"""Glue between providers, the DWG converter, the disk cache and the parser."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from ezdxf.document import Drawing

from cadbridge.cache import DiskCache
from cadbridge.cad.converter import DWGConverter
from cadbridge.cad.dwg import detect_dwg_version, sniff_format
from cadbridge.cad.loader import parse_dxf_file
from cadbridge.errors import FileTooLargeError, InvalidDrawingError, ProviderNotConfiguredError
from cadbridge.logs import log_event
from cadbridge.providers.base import FileInfo, ListResult, StorageProvider

logger = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass
class LoadedDrawing:
    provider: str
    info: FileInfo
    doc: Drawing
    source_format: str
    audit_errors: int = 0
    audit_fixes: int = 0
    # How a DWG was turned into the DXF we read: {"converter", "dwg_version", "dwg_release"}.
    conversion: dict[str, Any] | None = None
    _memo: dict[Any, Any] = field(default_factory=dict, repr=False)
    _memo_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def memo(self, key: Any, factory: Callable[[], T]) -> T:
        """Cache derived results (layer counts, text index...) for the life of the parsed document."""
        with self._memo_lock:
            if key in self._memo:
                return self._memo[key]
        value = factory()
        with self._memo_lock:
            if len(self._memo) > 64:
                self._memo.clear()
            self._memo[key] = value
        return value


def _write_scratch(data: bytes) -> Path:
    fd, name = tempfile.mkstemp(prefix="cadbridge-", suffix=".dxf")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return Path(name)


class DrawingService:
    def __init__(
        self,
        *,
        providers: dict[str, StorageProvider],
        converter: DWGConverter,
        cache: DiskCache,
        max_file_bytes: int,
        parsed_cache_entries: int = 4,
        list_cache_ttl: float = 30.0,
        default_provider: str | None = None,
    ) -> None:
        self.providers = providers
        self.converter = converter
        self.cache = cache
        self.max_file_bytes = max_file_bytes
        self.default_provider = default_provider or next(iter(providers), None)
        self._parsed: OrderedDict[tuple[str, str, str], LoadedDrawing] = OrderedDict()
        self._parsed_max = parsed_cache_entries
        self._loading: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._list_cache: dict[tuple[str, str, bool], tuple[float, ListResult]] = {}
        self._list_ttl = list_cache_ttl
        self.stats = {"parsed_hits": 0, "disk_hits": 0, "downloads": 0, "conversions": 0}

    # -- providers ------------------------------------------------------------
    def provider(self, name: str | None) -> StorageProvider:
        key = name or self.default_provider
        if key not in self.providers:
            configured = ", ".join(self.providers) or "none"
            raise ProviderNotConfiguredError(
                f"The storage provider '{key}' is not configured on this server. Configured providers: {configured}."
            )
        return self.providers[key]

    async def list_drawings(self, provider: str | None, folder: str | None, recursive: bool) -> ListResult:
        source = self.provider(provider)
        key = (source.name, folder or "", recursive)
        now = time.monotonic()
        cached = self._list_cache.get(key)
        if cached and now - cached[0] < self._list_ttl:
            return cached[1]
        result = await source.list_files(folder, recursive)
        result.files.sort(key=lambda f: f.path.lower())
        if self._list_ttl > 0:
            if len(self._list_cache) > 128:
                self._list_cache.clear()
            self._list_cache[key] = (now, result)
        return result

    # -- drawings -------------------------------------------------------------
    async def load(self, provider: str | None, file_id: str) -> LoadedDrawing:
        source = self.provider(provider)
        info = await source.get_metadata(file_id)
        if info.size is not None and info.size > self.max_file_bytes:
            raise FileTooLargeError(info.size, self.max_file_bytes)
        key = (source.name, info.id, info.version)

        hit = self._parsed_get(key)
        if hit is not None:
            self.stats["parsed_hits"] += 1
            return hit

        lock = self._loading.setdefault(key, asyncio.Lock())
        try:
            async with lock:  # concurrent requests for one file share a single download/convert/parse
                hit = self._parsed_get(key)
                if hit is not None:
                    self.stats["parsed_hits"] += 1
                    return hit
                loaded = await self._load_uncached(source, info)
                self._parsed_put(key, loaded)
                return loaded
        finally:
            if not lock.locked():
                self._loading.pop(key, None)

    def _cache_version(self, info: FileInfo) -> str:
        # A converted DWG also depends on the converter, so switching converters re-converts.
        return info.version if info.format == "dxf" else f"{info.version}|dwg:{self.converter.name}"

    async def _load_uncached(self, source: StorageProvider, info: FileInfo) -> LoadedDrawing:
        started = time.perf_counter()
        cache_version = self._cache_version(info)
        path = self.cache.get(source.name, info.id, cache_version)
        source_format = info.format
        conversion: dict[str, Any] | None = None
        scratch: Path | None = None
        if path is not None:
            self.stats["disk_hits"] += 1
            meta = await asyncio.to_thread(self.cache.get_meta, path)
            if meta.get("source_format") in ("dwg", "dxf"):
                source_format = meta["source_format"]
            if isinstance(meta.get("conversion"), dict):
                conversion = meta["conversion"]
        else:
            data = await source.download(info.id)
            self.stats["downloads"] += 1
            sniffed = sniff_format(data) or source_format
            source_format = sniffed
            if sniffed == "dwg":
                self.stats["conversions"] += 1
                dwg_version = detect_dwg_version(data)
                data = await self.converter.convert(data)
                conversion = {
                    "converter": self.converter.name,
                    "dwg_version": dwg_version.code if dwg_version else None,
                    "dwg_release": dwg_version.release if dwg_version else None,
                }
            meta = {"source_format": source_format, "conversion": conversion}
            try:
                path = await asyncio.to_thread(self.cache.put, source.name, info.id, cache_version, data, meta)
            except OSError as exc:
                # Cache full or not writable: keep serving, just without caching this file.
                log_event(logger, logging.WARNING, "cache_write_failed", exc_type=type(exc).__name__)
                path = scratch = await asyncio.to_thread(_write_scratch, data)
        try:
            parsed = await asyncio.to_thread(parse_dxf_file, path)
        except InvalidDrawingError:
            # Never keep an unreadable entry around: the next request should retry from the source.
            await asyncio.to_thread(self.cache.invalidate, source.name, info.id)
            raise
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)
        log_event(
            logger,
            logging.INFO,
            "drawing_loaded",
            provider=source.name,
            file_id=info.id,
            source_format=source_format,
            duration_ms=round((time.perf_counter() - started) * 1000),
        )
        return LoadedDrawing(
            provider=source.name,
            info=info,
            doc=parsed.doc,
            source_format=source_format,
            audit_errors=parsed.audit_errors,
            audit_fixes=parsed.audit_fixes,
            conversion=conversion,
        )

    def _parsed_get(self, key: tuple[str, str, str]) -> LoadedDrawing | None:
        loaded = self._parsed.get(key)
        if loaded is not None:
            self._parsed.move_to_end(key)
        return loaded

    def _parsed_put(self, key: tuple[str, str, str], loaded: LoadedDrawing) -> None:
        # Drop older versions of the same file, then trim to the LRU size.
        for other in [k for k in self._parsed if k[:2] == key[:2] and k != key]:
            del self._parsed[other]
        self._parsed[key] = loaded
        self._parsed.move_to_end(key)
        while len(self._parsed) > self._parsed_max:
            self._parsed.popitem(last=False)

    async def aclose(self) -> None:
        for source in self.providers.values():
            try:
                await source.aclose()
            except Exception:  # pragma: no cover - shutdown best effort
                log_event(logger, logging.WARNING, "provider_close_failed", provider=source.name)
