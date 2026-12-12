"""Local folder provider, for development, tests and on-premises deployments."""

from __future__ import annotations

import asyncio
import os
import stat
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from cadbridge.errors import FileTooLargeError, InvalidArgumentError, NotFoundError, UnsupportedFileError
from cadbridge.providers.base import FileInfo, ListResult, StorageProvider, is_cad_name, split_relative_path


class LocalProvider(StorageProvider):
    """Serves files under LOCAL_ROOT. File ids are POSIX paths relative to the root.

    Confinement: every id is split into safe segments (no '..'), joined onto the root,
    fully resolved (following symlinks) and required to still lie inside the resolved
    root. The final open uses O_NOFOLLOW so the last component cannot be swapped for a
    symlink between the check and the read.
    """

    name = "local"

    def __init__(self, root: Path, *, max_file_bytes: int, scan_limit: int = 10_000) -> None:
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(str(self.root))
        self.max_file_bytes = max_file_bytes
        self.scan_limit = scan_limit

    # -- confinement --------------------------------------------------------
    def _inside_root(self, path: Path) -> bool:
        return path == self.root or path.is_relative_to(self.root)

    def _resolve(self, relative: str, *, what: str) -> Path:
        try:
            segments = split_relative_path(relative, what=what)
        except InvalidArgumentError:
            if what == "file":
                raise NotFoundError() from None
            raise
        candidate = self.root.joinpath(*segments)
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            raise NotFoundError() if what == "file" else InvalidArgumentError(f"Folder not found: {relative}") from None
        if not self._inside_root(resolved):
            raise NotFoundError() if what == "file" else InvalidArgumentError(f"Folder not found: {relative}")
        return resolved

    def _relative_id(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _info(self, path: Path, st: os.stat_result) -> FileInfo:
        return FileInfo(
            id=self._relative_id(path),
            name=path.name,
            path=self._relative_id(path),
            size=st.st_size,
            modified_time=datetime.fromtimestamp(st.st_mtime, UTC),
            version=f"{st.st_mtime_ns}-{st.st_size}",
        )

    # -- interface ----------------------------------------------------------
    async def list_files(self, folder: str | None = None, recursive: bool = False) -> ListResult:
        return await asyncio.to_thread(self._list_sync, folder, recursive)

    def _list_sync(self, folder: str | None, recursive: bool) -> ListResult:
        start = self._resolve(folder or "", what="folder")
        if not start.is_dir():
            raise InvalidArgumentError(f"Not a folder: {folder}")
        result = ListResult()
        scanned = 0
        queue: deque[Path] = deque([start])
        while queue:
            directory = queue.popleft()
            try:
                entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
            except OSError:
                continue
            for entry in entries:
                scanned += 1
                if scanned > self.scan_limit:
                    result.truncated = True
                    return result
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if recursive:
                            queue.append(Path(entry.path))
                        continue
                    if not is_cad_name(entry.name):
                        continue
                    resolved = Path(entry.path).resolve(strict=True)
                    if not self._inside_root(resolved):
                        continue  # symlink pointing outside the root
                    st = resolved.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                # Report the in-root path the user sees (the link's location), not its target.
                link_path = Path(entry.path)
                info = self._info(link_path, st)
                result.files.append(info)
        return result

    async def get_metadata(self, file_id: str) -> FileInfo:
        return await asyncio.to_thread(self._metadata_sync, file_id)

    def _metadata_sync(self, file_id: str) -> FileInfo:
        path = self._resolve(file_id, what="file")
        try:
            st = path.stat()
        except OSError:
            raise NotFoundError() from None
        if not stat.S_ISREG(st.st_mode):
            raise NotFoundError()
        if not is_cad_name(path.name):
            raise UnsupportedFileError("Only .dwg and .dxf files can be read.")
        # Use the canonical id (resolved, relative) so cache keys are stable.
        return self._info(path, st)

    async def download(self, file_id: str) -> bytes:
        return await asyncio.to_thread(self._download_sync, file_id)

    def _download_sync(self, file_id: str) -> bytes:
        info = self._metadata_sync(file_id)
        if info.size is not None and info.size > self.max_file_bytes:
            raise FileTooLargeError(info.size, self.max_file_bytes)
        path = self.root.joinpath(*info.id.split("/"))
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            raise NotFoundError() from None
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(self.max_file_bytes + 1)
        if len(data) > self.max_file_bytes:
            raise FileTooLargeError(None, self.max_file_bytes)
        return data
