"""DWG/DXF format sniffing and DWG version detection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# Version strings stored in the first six bytes of a DWG file.
DWG_VERSIONS: dict[str, str] = {
    "MC0.0": "AutoCAD R1.0",
    "AC1.2": "AutoCAD R1.2",
    "AC1.40": "AutoCAD R1.40",
    "AC1.50": "AutoCAD R2.05",
    "AC2.10": "AutoCAD R2.10",
    "AC1001": "AutoCAD R2.5",
    "AC1002": "AutoCAD R2.6",
    "AC1003": "AutoCAD R9",
    "AC1004": "AutoCAD R10",
    "AC1006": "AutoCAD R10/R11",
    "AC1009": "AutoCAD R11/R12",
    "AC1012": "AutoCAD R13",
    "AC1014": "AutoCAD R14",
    "AC1015": "AutoCAD 2000-2002",
    "AC1018": "AutoCAD 2004-2006",
    "AC1021": "AutoCAD 2007-2009",
    "AC1024": "AutoCAD 2010-2012",
    "AC1027": "AutoCAD 2013-2017",
    "AC1032": "AutoCAD 2018 or later",
}

#: Oldest DWG version LibreDWG reads reliably (older versions are experimental).
LIBREDWG_MIN_RELIABLE = "AC1012"

_BINARY_DXF_SIGNATURE = b"AutoCAD Binary DXF"


@dataclass(frozen=True)
class DWGVersion:
    code: str  # e.g. "AC1032"
    release: str | None  # e.g. "AutoCAD 2018 or later"; None if unknown

    @property
    def label(self) -> str:
        return f"{self.release} ({self.code})" if self.release else f"unknown version {self.code}"


def detect_dwg_version(data: bytes) -> DWGVersion | None:
    """Return the DWG version from the file header, or None if this is not a DWG file."""
    head = data[:6]
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not (text.startswith("AC") or text.startswith("MC")):
        return None
    for code in sorted(DWG_VERSIONS, key=len, reverse=True):
        if text.startswith(code):
            return DWGVersion(code, DWG_VERSIONS[code])
    if text[:2] == "AC" and text[2:].isalnum():
        return DWGVersion(text, None)
    return None


def sniff_format(data: bytes) -> Literal["dwg", "dxf"] | None:
    """Identify DWG vs DXF from content (file extensions are sometimes wrong)."""
    if detect_dwg_version(data) is not None:
        return "dwg"
    if data.startswith(_BINARY_DXF_SIGNATURE):
        return "dxf"
    head = data[:2048].lstrip(b"\xef\xbb\xbf")
    lines = [line.strip() for line in head.splitlines()[:8]]
    # ASCII DXF starts with group code 0 then SECTION (comments with code 999 may precede it).
    for i in range(len(lines) - 1):
        if lines[i] == b"0" and lines[i + 1].upper() == b"SECTION":
            return "dxf"
    return None
