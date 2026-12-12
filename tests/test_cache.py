from __future__ import annotations

import os
from pathlib import Path

import ezdxf
import pytest

from cadbridge.cache import DiskCache
from cadbridge.errors import InvalidDrawingError
from cadbridge.server import build_service
from tests.conftest import make_settings

pytestmark = pytest.mark.anyio


def test_put_get_roundtrip(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=10_000)
    assert cache.get("local", "a.dxf", "v1") is None
    path = cache.put("local", "a.dxf", "v1", b"hello")
    assert path.read_bytes() == b"hello"
    assert cache.get("local", "a.dxf", "v1") == path
    assert cache.get("local", "a.dxf", "v2") is None
    assert cache.get("gdrive", "a.dxf", "v1") is None  # provider is part of the key


def test_new_version_replaces_old(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=10_000)
    old = cache.put("local", "a.dxf", "v1", b"old")
    new = cache.put("local", "a.dxf", "v2", b"new")
    assert not old.exists() and new.read_bytes() == b"new"
    assert cache.get("local", "a.dxf", "v1") is None
    other = cache.put("local", "b.dxf", "v1", b"other")
    assert new.exists() and other.exists()


def test_invalidate(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=10_000)
    cache.put("local", "a.dxf", "v1", b"x")
    cache.invalidate("local", "a.dxf")
    assert cache.entries() == []


def test_lru_eviction(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=250)
    a = cache.put("p", "a", "v", b"a" * 100)
    b = cache.put("p", "b", "v", b"b" * 100)
    os.utime(a, (1000, 1000))
    os.utime(b, (2000, 2000))
    assert cache.get("p", "a", "v") == a  # touching 'a' makes it most recently used
    c = cache.put("p", "c", "v", b"c" * 100)
    assert a.exists() and c.exists() and not b.exists()
    assert cache.total_bytes() <= 250


def test_new_entry_is_kept_even_if_larger_than_cap(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=10)
    big = cache.put("p", "big", "v", b"x" * 100)
    assert big.exists()


def test_cache_dir_is_private(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "c", max_bytes=10)
    assert (cache.directory.stat().st_mode & 0o777) == 0o700
    path = cache.put("p", "a", "v", b"x")
    assert (path.stat().st_mode & 0o077) == 0


def _rewrite_with_extra_line(path: Path) -> None:
    doc = ezdxf.readfile(path)
    doc.modelspace().add_line((0, 0), (1, 1))
    doc.saveas(path)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


async def test_service_reuses_and_invalidates(tmp_path: Path, sample_root: Path) -> None:
    settings = make_settings(tmp_path, sample_root)
    service = build_service(settings)
    first = await service.load("local", "plans/Level-2.dxf")
    assert service.stats["downloads"] == 1
    again = await service.load("local", "plans/Level-2.dxf")
    assert again is first and service.stats["parsed_hits"] == 1

    # A fresh service (new process) with the same cache dir reads from disk, not the source.
    service2 = build_service(settings)
    await service2.load("local", "plans/Level-2.dxf")
    assert service2.stats["disk_hits"] == 1 and service2.stats["downloads"] == 0

    # Changing the file (new modified time) invalidates both caches.
    before = len(first.doc.modelspace())
    _rewrite_with_extra_line(sample_root / "plans" / "Level-2.dxf")
    reloaded = await service.load("local", "plans/Level-2.dxf")
    assert reloaded is not first
    assert len(reloaded.doc.modelspace()) == before + 1
    assert service.stats["downloads"] == 2
    assert len(service.cache.entries()) == 1  # the old version's file was removed


async def test_concurrent_loads_share_one_download(tmp_path: Path, sample_root: Path) -> None:
    import asyncio

    service = build_service(make_settings(tmp_path, sample_root))
    results = await asyncio.gather(*[service.load("local", "Site-Plan-A.dxf") for _ in range(5)])
    assert all(r is results[0] for r in results)
    assert service.stats["downloads"] == 1


async def test_corrupt_cache_entry_recovers(tmp_path: Path, sample_root: Path) -> None:
    settings = make_settings(tmp_path, sample_root)
    service = build_service(settings)
    info = await service.provider("local").get_metadata("plans/Level-2.dxf")
    service.cache.put("local", info.id, info.version, b"garbage")
    with pytest.raises(InvalidDrawingError):
        await service.load("local", "plans/Level-2.dxf")
    assert service.cache.entries() == []  # bad entry dropped
    loaded = await service.load("local", "plans/Level-2.dxf")
    assert len(loaded.doc.modelspace()) == 2


async def test_parsed_lru_is_bounded(tmp_path: Path, sample_root: Path) -> None:
    service = build_service(make_settings(tmp_path, sample_root, parsed_cache_entries=1))
    await service.load("local", "plans/Level-2.dxf")
    await service.load("local", "Site-Plan-A.dxf")
    assert len(service._parsed) == 1


def test_unwritable_cache_dir_is_a_config_error(tmp_path: Path, sample_root: Path, monkeypatch) -> None:
    from cadbridge import cache as cache_module
    from cadbridge.errors import ConfigError
    from cadbridge.server import create_app

    def read_only_fs(*args, **kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(cache_module.tempfile, "mkstemp", read_only_fs)
    with pytest.raises(ConfigError, match="CACHE_DIR .* is not writable"):
        create_app(make_settings(tmp_path, sample_root))

    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.undo()
    with pytest.raises(ConfigError, match="is not writable"):
        create_app(make_settings(tmp_path, sample_root, cache_dir=blocker / "cache"))


async def test_cache_write_failure_still_serves(tmp_path: Path, sample_root: Path, monkeypatch) -> None:
    service = build_service(make_settings(tmp_path, sample_root))

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(service.cache, "put", disk_full)
    loaded = await service.load("local", "plans/Level-2.dxf")
    assert len(loaded.doc.modelspace()) == 2
