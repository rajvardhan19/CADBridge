"""DWG conversion: fake ODA/LibreDWG executables stand in for the real CLIs."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest
from mcp import Client

from cadbridge.cad.converter import LibreDWGConverter, NoConverter, ODAConverter, build_converter
from cadbridge.cad.dwg import detect_dwg_version, sniff_format
from cadbridge.errors import ConversionError, ConverterMissingError, UnsupportedDWGVersionError
from cadbridge.server import build_mcp, build_service
from tests.conftest import call, error_text, make_settings

pytestmark = pytest.mark.anyio

DWG_2018 = b"AC1032" + b"\x00" * 64


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time, shutil\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def fake_dxf(sample_root: Path) -> Path:
    return sample_root / "plans" / "Level-2.dxf"


@pytest.fixture
def fake_oda(tmp_path: Path, fake_dxf: Path) -> tuple[Path, Path]:
    """ODA-style CLI: <in_dir> <out_dir> <version> <type> <recurse> <audit> <filter>. Records argv and env."""
    record = tmp_path / "oda-record.json"
    script = _script(
        tmp_path / "FakeODA",
        f"""
in_dir, out_dir = sys.argv[1], sys.argv[2]
data = open(os.path.join(in_dir, 'input.dwg'), 'rb').read()
json.dump({{'argv': sys.argv[1:], 'env': sorted(os.environ), 'header': data[:6].decode()}}, open({str(record)!r}, 'w'))
shutil.copy({str(fake_dxf)!r}, os.path.join(out_dir, 'input.dxf'))
""",
    )
    return script, record


@pytest.fixture
def fake_libredwg(tmp_path: Path, fake_dxf: Path) -> tuple[Path, Path]:
    record = tmp_path / "libredwg-record.json"
    script = _script(
        tmp_path / "fake-dwg2dxf",
        f"""
args = sys.argv[1:]
out = args[args.index('-o') + 1]
json.dump({{'argv': args}}, open({str(record)!r}, 'w'))
shutil.copy({str(fake_dxf)!r}, out)
""",
    )
    return script, record


def test_detect_dwg_version() -> None:
    assert detect_dwg_version(b"AC1032xyz").code == "AC1032"
    assert detect_dwg_version(b"AC1032xyz").release == "AutoCAD 2018 or later"
    assert detect_dwg_version(b"AC1015").release == "AutoCAD 2000-2002"
    assert detect_dwg_version(b"AC1.50").code == "AC1.50"
    unknown = detect_dwg_version(b"AC1099")
    assert unknown.code == "AC1099" and unknown.release is None
    assert detect_dwg_version(b"  0\nSECTION") is None
    assert detect_dwg_version(b"\xff\xfe\x00") is None


def test_sniff_format(sample_root: Path) -> None:
    assert sniff_format(DWG_2018) == "dwg"
    assert sniff_format((sample_root / "Site-Plan-A.dxf").read_bytes()) == "dxf"
    assert sniff_format(b"AutoCAD Binary DXF\r\n\x1a\x00rest") == "dxf"
    assert sniff_format(b"999\ncomment\n0\nSECTION\n") == "dxf"
    assert sniff_format(b"hello world") is None


async def test_oda_converter_success_and_safe_invocation(fake_oda, monkeypatch: pytest.MonkeyPatch) -> None:
    script, record = fake_oda
    monkeypatch.setenv("MS_CLIENT_SECRET", "must-not-leak")
    monkeypatch.setenv("CADBRIDGE_API_TOKEN", "must-not-leak-either")
    converter = ODAConverter(str(script), output_version="ACAD2013", timeout=30)
    dxf = await converter.convert(DWG_2018)
    assert sniff_format(dxf) == "dxf"
    seen = json.loads(record.read_text())
    in_dir, out_dir, *rest = seen["argv"]
    assert Path(in_dir).name == "in" and Path(out_dir).name == "out"
    assert rest == ["ACAD2013", "DXF", "0", "1", "input.dwg"]
    assert seen["header"] == "AC1032"
    assert "MS_CLIENT_SECRET" not in seen["env"] and "CADBRIDGE_API_TOKEN" not in seen["env"]
    assert "QT_QPA_PLATFORM" in seen["env"] and "HOME" in seen["env"]
    assert not Path(in_dir).exists()  # temp dir cleaned up


async def test_libredwg_converter_success(fake_libredwg) -> None:
    script, record = fake_libredwg
    dxf = await LibreDWGConverter(str(script), timeout=30).convert(DWG_2018)
    assert sniff_format(dxf) == "dxf"
    argv = json.loads(record.read_text())["argv"]
    assert argv[0] == "-y" and argv[1] == "-o" and argv[2].endswith("output.dxf") and argv[3].endswith("input.dwg")


async def test_missing_converter_binary() -> None:
    converter = ODAConverter("definitely-not-installed-oda-xyz", timeout=5)
    assert converter.is_available() is False
    with pytest.raises(ConverterMissingError, match="not installed"):
        await converter.convert(DWG_2018)


async def test_no_converter_message() -> None:
    with pytest.raises(ConverterMissingError, match="DWG_CONVERTER=none"):
        await NoConverter().convert(DWG_2018)


async def test_non_dwg_input_rejected(fake_oda) -> None:
    script, _ = fake_oda
    with pytest.raises(ConversionError, match="does not look like a DWG"):
        await ODAConverter(str(script), timeout=5).convert(b"not a dwg at all")


async def test_converter_failure_without_output(tmp_path: Path) -> None:
    script = _script(tmp_path / "failing", "sys.exit(3)")
    with pytest.raises(ConversionError) as info:
        await ODAConverter(str(script), timeout=10).convert(DWG_2018)
    assert "exit code 3" in info.value.message and "AutoCAD 2018" in info.value.message


async def test_unknown_dwg_version_is_reported(tmp_path: Path) -> None:
    script = _script(tmp_path / "failing", "sys.exit(1)")
    with pytest.raises(UnsupportedDWGVersionError, match="AC1099"):
        await ODAConverter(str(script), timeout=10).convert(b"AC1099" + b"\x00" * 32)


async def test_libredwg_old_versions_explained(tmp_path: Path) -> None:
    script = _script(tmp_path / "failing", "sys.exit(1)")
    with pytest.raises(UnsupportedDWGVersionError, match="older than R13"):
        await LibreDWGConverter(str(script), timeout=10).convert(b"AC1009" + b"\x00" * 32)


async def test_converter_timeout_kills_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    script = _script(tmp_path / "slow", f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)")
    started = time.monotonic()
    with pytest.raises(ConversionError, match="timed out after 1 seconds"):
        await ODAConverter(str(script), timeout=1).convert(DWG_2018)
    assert time.monotonic() - started < 10
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_build_converter_and_bad_oda_version() -> None:
    kwargs = dict(oda_path="x", oda_output_version="ACAD2018", libredwg_path="y", timeout=1, concurrency=1)
    assert isinstance(build_converter("none", **kwargs), NoConverter)
    assert isinstance(build_converter("oda", **kwargs), ODAConverter)
    assert isinstance(build_converter("libredwg", **kwargs), LibreDWGConverter)
    with pytest.raises(ValueError):
        ODAConverter("x", output_version="2018; rm -rf /", timeout=1)


async def test_dwg_end_to_end_with_cache(tmp_path: Path, sample_root: Path, fake_oda) -> None:
    script, _ = fake_oda
    # A hostile file name never reaches the converter's command line.
    hostile = sample_root / "$(touch PWNED); rm -rf ~.dwg"
    shutil.copy(sample_root / "Old-Survey.dwg", hostile)
    settings = make_settings(tmp_path, sample_root, dwg_converter="oda", oda_converter_path=str(script))
    service = build_service(settings)
    async with Client(build_mcp(settings, service)) as client:
        for file_id in ("Old-Survey.dwg", hostile.name):
            result, data = await call(client, "get_drawing_summary", {"file_id": file_id})
            assert not result.is_error, result.content[0].text
            assert data["source_format"] == "dwg"
        await call(client, "list_layers", {"file_id": "Old-Survey.dwg"})
    assert service.stats["conversions"] == 2  # once per file, then served from cache
    assert not (sample_root / "PWNED").exists() and not Path("PWNED").exists()

    service2 = build_service(settings)  # same cache dir, e.g. after a restart
    await service2.load("local", "Old-Survey.dwg")
    assert service2.stats["conversions"] == 0 and service2.stats["disk_hits"] == 1


async def test_dwg_failure_surfaces_friendly_error(tmp_path: Path, sample_root: Path) -> None:
    script = _script(tmp_path / "failing", "sys.exit(2)")
    settings = make_settings(tmp_path, sample_root, dwg_converter="libredwg", libredwg_dwg2dxf_path=str(script))
    async with Client(build_mcp(settings, build_service(settings))) as client:
        result, _ = await call(client, "get_drawing_summary", {"file_id": "Old-Survey.dwg"})
        text = error_text(result)
        assert "could not convert this DWG" in text and "Saving it as DXF" in text


async def test_misnamed_files_are_sniffed(tmp_path: Path, sample_root: Path, fake_oda) -> None:
    # A DXF saved with a .dwg extension is parsed directly, no converter needed.
    shutil.copy(sample_root / "plans" / "Level-2.dxf", sample_root / "actually-dxf.dwg")
    settings = make_settings(tmp_path, sample_root)  # DWG_CONVERTER=none
    service = build_service(settings)
    loaded = await service.load("local", "actually-dxf.dwg")
    assert loaded.source_format == "dxf" and service.stats["conversions"] == 0
