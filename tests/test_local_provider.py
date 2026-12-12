from __future__ import annotations

import os
from pathlib import Path

import pytest

from cadbridge.errors import FileTooLargeError, InvalidArgumentError, NotFoundError, UnsupportedFileError
from cadbridge.providers.local import LocalProvider

pytestmark = pytest.mark.anyio

MB = 1024 * 1024


@pytest.fixture
def provider(sample_root: Path) -> LocalProvider:
    return LocalProvider(sample_root, max_file_bytes=100 * MB)


async def test_lists_only_cad_files_in_root(provider: LocalProvider) -> None:
    result = await provider.list_files()
    names = sorted(f.name for f in result.files)
    assert names == ["Grid-Many.dxf", "Old-Survey.dwg", "Site-Plan-A.dxf"]
    assert not result.truncated


async def test_recursive_listing_and_paths(provider: LocalProvider) -> None:
    result = await provider.list_files(recursive=True)
    by_id = {f.id: f for f in result.files}
    assert "plans/Level-2.dxf" in by_id
    info = by_id["plans/Level-2.dxf"]
    assert info.path == "plans/Level-2.dxf" and info.format == "dxf" and info.size and info.modified_time


async def test_subfolder_listing(provider: LocalProvider) -> None:
    result = await provider.list_files("plans")
    assert [f.id for f in result.files] == ["plans/Level-2.dxf"]
    result = await provider.list_files("/plans/")
    assert [f.id for f in result.files] == ["plans/Level-2.dxf"]


async def test_scan_limit_truncates(sample_root: Path) -> None:
    provider = LocalProvider(sample_root, max_file_bytes=MB, scan_limit=2)
    result = await provider.list_files(recursive=True)
    assert result.truncated


TRAVERSAL_IDS = [
    "../outside.dxf",
    "../../outside.dxf",
    "plans/../../outside.dxf",
    "..\\outside.dxf",
    "plans\\..\\..\\outside.dxf",
    "/etc/passwd",
    "../../../../../../etc/passwd",
    "%2e%2e/outside.dxf",
    "outside.dxf\x00.dxf",
    "....//outside.dxf",
    "",
    ".",
    "plans/..",
]


@pytest.mark.parametrize("file_id", TRAVERSAL_IDS)
async def test_traversal_ids_are_not_found(provider: LocalProvider, file_id: str) -> None:
    with pytest.raises(NotFoundError):
        await provider.get_metadata(file_id)
    with pytest.raises(NotFoundError):
        await provider.download(file_id)


async def test_absolute_path_inside_root_is_not_accepted_as_absolute(provider: LocalProvider, sample_root: Path) -> None:
    # Ids are always relative to the root: an absolute path is re-rooted, not honoured.
    with pytest.raises(NotFoundError):
        await provider.get_metadata(str((sample_root / "Site-Plan-A.dxf").resolve()))


@pytest.mark.parametrize("folder", ["..", "../", "plans/../..", "..\\", "a/../../.."])
async def test_folder_traversal_rejected(provider: LocalProvider, folder: str) -> None:
    with pytest.raises(InvalidArgumentError):
        await provider.list_files(folder)


async def test_missing_folder(provider: LocalProvider) -> None:
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("does-not-exist")


async def test_symlinked_file_pointing_outside_is_blocked(provider: LocalProvider, sample_root: Path) -> None:
    os.symlink(sample_root.parent / "outside.dxf", sample_root / "sneaky.dxf")
    with pytest.raises(NotFoundError):
        await provider.get_metadata("sneaky.dxf")
    with pytest.raises(NotFoundError):
        await provider.download("sneaky.dxf")
    names = [f.name for f in (await provider.list_files()).files]
    assert "sneaky.dxf" not in names


async def test_symlinked_folder_pointing_outside_is_blocked(provider: LocalProvider, sample_root: Path) -> None:
    os.symlink(sample_root.parent, sample_root / "escape")
    with pytest.raises(NotFoundError):
        await provider.get_metadata("escape/outside.dxf")
    with pytest.raises(InvalidArgumentError):
        await provider.list_files("escape")
    ids = [f.id for f in (await provider.list_files(recursive=True)).files]
    assert not any(i.startswith("escape") for i in ids)


async def test_symlink_inside_root_is_allowed(provider: LocalProvider, sample_root: Path) -> None:
    os.symlink(sample_root / "plans" / "Level-2.dxf", sample_root / "alias.dxf")
    info = await provider.get_metadata("alias.dxf")
    assert info.id == "plans/Level-2.dxf"  # canonical id
    assert (await provider.download("alias.dxf")).startswith(b"  0")


async def test_non_cad_file_rejected(provider: LocalProvider) -> None:
    with pytest.raises(UnsupportedFileError):
        await provider.get_metadata("notes.txt")


async def test_directory_is_not_a_file(provider: LocalProvider) -> None:
    with pytest.raises(NotFoundError):
        await provider.get_metadata("plans")


async def test_download_enforces_size_limit(sample_root: Path) -> None:
    provider = LocalProvider(sample_root, max_file_bytes=1000)
    with pytest.raises(FileTooLargeError):
        await provider.download("Site-Plan-A.dxf")


async def test_download_returns_bytes(provider: LocalProvider) -> None:
    data = await provider.download("Site-Plan-A.dxf")
    assert b"SECTION" in data[:200]
