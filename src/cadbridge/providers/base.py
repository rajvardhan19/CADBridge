"""Storage provider interface and the path rules every provider shares."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from cadbridge.errors import InvalidArgumentError

CAD_EXTENSIONS: tuple[str, ...] = (".dwg", ".dxf")


def is_cad_name(name: str) -> bool:
    return name.lower().endswith(CAD_EXTENSIONS)


def split_relative_path(path: str | None, *, what: str = "folder") -> list[str]:
    """Split a user-supplied path (relative to the provider root) into safe segments.

    Leading slashes are ignored (paths are always relative to the root), backslashes are
    treated as separators, '.' segments are dropped, and '..' or control characters are
    rejected outright, so a path can never climb out of the root.
    """
    if not path:
        return []
    if any(ord(ch) < 32 for ch in path):
        raise InvalidArgumentError(f"The {what} path contains control characters.")
    segments = []
    for segment in path.replace("\\", "/").split("/"):
        segment = segment.strip()
        if segment in ("", "."):
            continue
        if segment == "..":
            raise InvalidArgumentError(
                f"The {what} path may not contain '..'. Paths are relative to the configured root folder."
            )
        segments.append(segment)
    return segments


def join_path(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


@dataclass(frozen=True)
class FileInfo:
    """A drawing file inside the provider root."""

    id: str
    name: str
    path: str  # POSIX path relative to the provider root, e.g. "Plans/Level-2.dxf"
    size: int | None
    modified_time: datetime | None
    version: str  # changes whenever the file content changes; part of the cache key

    @property
    def format(self) -> Literal["dwg", "dxf"]:
        return "dwg" if self.name.lower().endswith(".dwg") else "dxf"


@dataclass
class ListResult:
    files: list[FileInfo] = field(default_factory=list)
    truncated: bool = False  # True when the scan stopped at LIST_SCAN_LIMIT


class StorageProvider(ABC):
    """Read-only access to .dwg/.dxf files under one configured root folder.

    Implementations must guarantee that nothing outside the root is reachable through
    `get_metadata` or `download`, whatever id is passed, and report such ids exactly
    like missing files (`NotFoundError`).
    """

    name: str

    @abstractmethod
    async def list_files(self, folder: str | None = None, recursive: bool = False) -> ListResult:
        """List .dwg/.dxf files in `folder` (relative to the root; None means the root)."""

    @abstractmethod
    async def get_metadata(self, file_id: str) -> FileInfo:
        """Return metadata for a drawing inside the root, or raise NotFoundError."""

    @abstractmethod
    async def download(self, file_id: str) -> bytes:
        """Return the file's bytes. Re-checks confinement and enforces the size limit."""

    async def check_access(self) -> None:
        """Optional metadata probe; the health check also performs a fresh folder listing."""

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release network clients and other resources."""
