"""Pluggable DWG -> DXF conversion.

Converters run as subprocesses with an explicit argument list (never a shell), a
timeout, a concurrency cap, a private temporary directory and a minimal environment
(so the server's secrets are not passed to third-party binaries). Input files are
always written under a fixed name, so names from the drive never reach a command line.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from cadbridge.cad.dwg import LIBREDWG_MIN_RELIABLE, DWGVersion, detect_dwg_version
from cadbridge.errors import ConversionError, ConverterMissingError, UnsupportedDWGVersionError
from cadbridge.logs import log_event

logger = logging.getLogger(__name__)

# Environment variables a converter may legitimately need. Everything else is dropped.
_ENV_PASSTHROUGH = ("PATH", "LD_LIBRARY_PATH", "DISPLAY", "XAUTHORITY", "QT_QPA_PLATFORM", "SYSTEMROOT")


class DWGConverter(ABC):
    name: str = "none"
    label: str = "DWG converter"

    @abstractmethod
    async def convert(self, dwg: bytes) -> bytes:
        """Convert DWG bytes to DXF bytes or raise a CADBridgeError."""

    def is_available(self) -> bool:
        return False


class NoConverter(DWGConverter):
    name = "none"

    async def convert(self, dwg: bytes) -> bytes:
        raise ConverterMissingError(
            "This server has no DWG converter configured (DWG_CONVERTER=none), so it can only read DXF "
            "files. Save the drawing as DXF, or ask the administrator to install the ODA File Converter "
            "or LibreDWG and set DWG_CONVERTER."
        )


class SubprocessConverter(DWGConverter):
    """Shared subprocess handling for CLI converters."""

    def __init__(self, executable: str, *, timeout: float, concurrency: int = 2) -> None:
        self.executable = executable
        self.timeout = timeout
        self._semaphore = asyncio.Semaphore(concurrency)

    def is_available(self) -> bool:
        return shutil.which(self.executable) is not None

    def _resolve_executable(self) -> str:
        found = shutil.which(self.executable)
        if not found:
            raise ConverterMissingError(
                f"DWG conversion is configured to use the {self.label}, but '{self.executable}' is not "
                "installed on this server. Ask the administrator to install it, or provide the drawing as DXF."
            )
        return found

    @staticmethod
    def _environment(home: Path) -> dict[str, str]:
        env = {key: os.environ[key] for key in _ENV_PASSTHROUGH if key in os.environ}
        env.setdefault("PATH", os.defpath)
        env.setdefault("QT_QPA_PLATFORM", "offscreen")  # ODA File Converter is a Qt app
        env.update({"HOME": str(home), "TMPDIR": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
        return env

    @abstractmethod
    def _build_command(self, executable: str, workdir: Path) -> tuple[list[str], Path, Path]:
        """Return (argv, input path to write, expected output path)."""

    async def convert(self, dwg: bytes) -> bytes:
        version = detect_dwg_version(dwg)
        if version is None:
            raise ConversionError("This file does not look like a DWG drawing (its header is not a DWG header).")
        executable = self._resolve_executable()
        async with self._semaphore:
            with tempfile.TemporaryDirectory(prefix="cadbridge-convert-") as tmp:
                workdir = Path(tmp)
                argv, input_path, output_path = self._build_command(executable, workdir)
                input_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                input_path.write_bytes(dwg)
                returncode = await self._run(argv, workdir)
                if output_path.is_file() and output_path.stat().st_size > 0:
                    if returncode != 0:
                        log_event(logger, logging.INFO, "converter_nonzero_exit_with_output",
                                  converter=self.name, returncode=returncode)
                    return output_path.read_bytes()
                log_event(logger, logging.WARNING, "converter_failed", converter=self.name,
                          returncode=returncode, dwg_version=version.code)
                raise self._failure(version, returncode)

    async def _run(self, argv: list[str], workdir: Path) -> int:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=workdir,
                env=self._environment(workdir),
                start_new_session=True,  # own process group, so a timeout kills any children too
            )
        except OSError as exc:
            raise ConverterMissingError(
                f"The {self.label} could not be started ({type(exc).__name__}). Check that it is installed "
                "and executable."
            ) from None
        try:
            return await asyncio.wait_for(process.wait(), timeout=self.timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            log_event(logger, logging.WARNING, "converter_timeout", converter=self.name, timeout_s=self.timeout)
            raise ConversionError(
                f"DWG conversion timed out after {self.timeout:.0f} seconds. The drawing may be very large; "
                "the administrator can raise CONVERTER_TIMEOUT_SECONDS, or you can provide it as DXF."
            ) from None

    def _failure(self, version: DWGVersion, returncode: int) -> Exception:
        if version.release is None:
            return UnsupportedDWGVersionError(
                f"This DWG uses {version.label}, which the {self.label} could not read. Save it as DXF, or as "
                "an AutoCAD 2018 DWG, and try again."
            )
        return ConversionError(
            f"The {self.label} could not convert this DWG ({version.label}; exit code {returncode}). The file "
            "may be damaged, password-protected, or use features the converter does not support. Saving it "
            "as DXF from AutoCAD usually works."
        )


class ODAConverter(SubprocessConverter):
    """Open Design Alliance File Converter.

    CLI: ODAFileConverter <in_dir> <out_dir> <out_version> <out_type> <recurse> <audit> [filter]
    """

    name = "oda"
    label = "ODA File Converter"

    def __init__(self, executable: str, *, output_version: str = "ACAD2018", timeout: float, concurrency: int = 2):
        super().__init__(executable, timeout=timeout, concurrency=concurrency)
        if not output_version.startswith("ACAD") or not output_version[4:].isdigit():
            raise ValueError("ODA_OUTPUT_VERSION must look like ACAD2018")
        self.output_version = output_version

    def _build_command(self, executable: str, workdir: Path) -> tuple[list[str], Path, Path]:
        in_dir, out_dir = workdir / "in", workdir / "out"
        argv = [executable, str(in_dir), str(out_dir), self.output_version, "DXF", "0", "1", "input.dwg"]
        return argv, in_dir / "input.dwg", out_dir / "input.dxf"


class LibreDWGConverter(SubprocessConverter):
    """GNU LibreDWG's dwg2dxf. CLI: dwg2dxf -y -o <out.dxf> <in.dwg>"""

    name = "libredwg"
    label = "LibreDWG converter (dwg2dxf)"

    def _build_command(self, executable: str, workdir: Path) -> tuple[list[str], Path, Path]:
        input_path, output_path = workdir / "input.dwg", workdir / "output.dxf"
        argv = [executable, "-y", "-o", str(output_path), str(input_path)]
        return argv, input_path, output_path

    def _failure(self, version: DWGVersion, returncode: int) -> Exception:
        if version.release is not None and version.code < LIBREDWG_MIN_RELIABLE and version.code.startswith("AC1"):
            return UnsupportedDWGVersionError(
                f"This DWG is {version.label}. LibreDWG only has experimental support for DWG versions older "
                "than R13, and it could not read this one. Save it as DXF or as a newer DWG version."
            )
        return super()._failure(version, returncode)


def build_converter(kind: str, *, oda_path: str, oda_output_version: str, libredwg_path: str,
                    timeout: float, concurrency: int) -> DWGConverter:
    if kind == "oda":
        return ODAConverter(oda_path, output_version=oda_output_version, timeout=timeout, concurrency=concurrency)
    if kind == "libredwg":
        return LibreDWGConverter(libredwg_path, timeout=timeout, concurrency=concurrency)
    return NoConverter()
