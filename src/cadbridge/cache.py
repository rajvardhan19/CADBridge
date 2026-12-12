"""On-disk LRU cache of normalized DXF files (converted DWG or downloaded DXF).

Entries are named `<file-hash>-<version-hash>.dxf`, where file-hash identifies
(provider, file id) and version-hash identifies the file version (modified time,
size, etag). Storing a new version of a file deletes the older versions, so a
changed modified time invalidates the cache. Recency is tracked with the entry's
mtime, which is bumped on every hit; when the total size exceeds the cap the
least recently used entries are evicted.

Each entry may carry a small JSON sidecar (`.meta.json`) recording how the DXF was
produced (source format, DWG version, converter), so answers stay traceable when they
are served from the cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path


def _digest(*parts: str, length: int) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:length]


class DiskCache:
    SUFFIX = ".dxf"
    META_SUFFIX = ".meta.json"
    MAX_META_BYTES = 16 * 1024

    def __init__(self, directory: Path, max_bytes: int) -> None:
        self.directory = Path(directory)
        self.max_bytes = max_bytes
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise self._not_writable(exc) from None
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        self._check_writable()
        self._lock = threading.Lock()

    def _check_writable(self) -> None:
        try:
            fd, probe = tempfile.mkstemp(dir=self.directory, prefix=".probe-")
            os.close(fd)
            os.unlink(probe)
        except OSError as exc:
            raise self._not_writable(exc) from None

    def _not_writable(self, exc: OSError) -> PermissionError:
        return PermissionError(
            f"CACHE_DIR {self.directory} is not writable ({type(exc).__name__}). Point CACHE_DIR at a writable "
            "folder; in a read-only container, mount a volume or tmpfs there."
        )

    @staticmethod
    def file_key(provider: str, file_id: str) -> str:
        return _digest(provider, file_id, length=32)

    @staticmethod
    def version_key(version: str) -> str:
        return _digest(version, length=16)

    def path_for(self, provider: str, file_id: str, version: str) -> Path:
        name = f"{self.file_key(provider, file_id)}-{self.version_key(version)}{self.SUFFIX}"
        return self.directory / name

    def get(self, provider: str, file_id: str, version: str) -> Path | None:
        path = self.path_for(provider, file_id, version)
        with self._lock:
            try:
                os.utime(path)  # mark as most recently used
            except FileNotFoundError:
                return None
            return path

    @classmethod
    def meta_path(cls, entry: Path) -> Path:
        return entry.with_name(entry.name[: -len(cls.SUFFIX)] + cls.META_SUFFIX)

    def get_meta(self, entry: Path) -> dict:
        """The entry's sidecar metadata, or {} if it is missing or unreadable."""
        try:
            with open(self.meta_path(entry), "rb") as fh:
                raw = fh.read(self.MAX_META_BYTES + 1)
            meta = json.loads(raw) if len(raw) <= self.MAX_META_BYTES else {}
            return meta if isinstance(meta, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_atomic(self, target: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(dir=self.directory, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def put(self, provider: str, file_id: str, version: str, data: bytes, meta: dict | None = None) -> Path:
        target = self.path_for(provider, file_id, version)
        if meta:
            # Sidecar first: a reader that finds the .dxf always finds its metadata too.
            self._write_atomic(self.meta_path(target), json.dumps(meta, separators=(",", ":")).encode())
        else:
            self.meta_path(target).unlink(missing_ok=True)
        self._write_atomic(target, data)
        with self._lock:
            self._remove_other_versions(target)
            self._evict(protect=target)
        return target

    def invalidate(self, provider: str, file_id: str) -> None:
        prefix = self.file_key(provider, file_id) + "-"
        with self._lock:
            for entry in self.directory.glob(prefix + "*" + self.SUFFIX):
                self._unlink(entry)

    def _unlink(self, entry: Path) -> None:
        entry.unlink(missing_ok=True)
        self.meta_path(entry).unlink(missing_ok=True)

    def entries(self) -> list[Path]:
        return sorted(p for p in self.directory.glob("*" + self.SUFFIX) if not p.name.startswith("."))

    def total_bytes(self) -> int:
        total = 0
        for entry in self.entries():
            try:
                total += entry.stat().st_size
            except FileNotFoundError:
                pass
        return total

    def _remove_other_versions(self, keep: Path) -> None:
        prefix = keep.name.split("-", 1)[0] + "-"
        for entry in self.directory.glob(prefix + "*" + self.SUFFIX):
            if entry != keep:
                self._unlink(entry)

    def _evict(self, protect: Path | None = None) -> None:
        stats: list[tuple[float, int, Path]] = []
        total = 0
        for entry in self.entries():
            try:
                st = entry.stat()
            except FileNotFoundError:
                continue
            stats.append((st.st_mtime, st.st_size, entry))
            total += st.st_size
        if total <= self.max_bytes:
            return
        stats.sort(key=lambda item: item[0])  # oldest access first
        for _mtime, size, entry in stats:
            if total <= self.max_bytes:
                break
            if entry == protect:
                continue
            self._unlink(entry)
            total -= size
