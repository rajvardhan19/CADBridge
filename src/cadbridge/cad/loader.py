"""Parse DXF files into ezdxf documents."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ezdxf import recover
from ezdxf.document import Drawing

from cadbridge.errors import InvalidDrawingError
from cadbridge.logs import log_event

logger = logging.getLogger(__name__)


@dataclass
class ParsedDXF:
    doc: Drawing
    audit_errors: int
    audit_fixes: int


def parse_dxf_file(path: Path) -> ParsedDXF:
    """Read a (possibly damaged) ASCII or binary DXF file in ezdxf's recover mode."""
    try:
        doc, auditor = recover.readfile(str(path))
    except Exception as exc:  # ezdxf raises a range of types for malformed input
        log_event(logger, logging.INFO, "dxf_parse_failed", exc_type=type(exc).__name__)
        raise InvalidDrawingError(
            "The file could not be read as a DXF drawing. It may be damaged, encrypted, or not really a "
            "DXF file. Re-saving it from AutoCAD usually fixes this."
        ) from None
    return ParsedDXF(doc=doc, audit_errors=len(auditor.errors), audit_fixes=len(auditor.fixes))
