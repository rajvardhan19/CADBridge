"""Turn an ezdxf document into compact, JSON-friendly facts.

All functions are pure (they only read the document) and return plain dicts/lists.
Strings that come from the drawing are cleaned of control characters and truncated,
because they are untrusted content.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from typing import Any

from ezdxf import bbox
from ezdxf import path as ezpath
from ezdxf import units as ezunits
from ezdxf.document import Drawing
from ezdxf.entities import DXFGraphic

from cadbridge.cad.dwg import DWG_VERSIONS
from cadbridge.errors import InvalidArgumentError

PRECISION = 4
MAX_TEXT_CHARS = 1000
MAX_SHORT_TEXT_CHARS = 200
MAX_VERTICES = 50
MAX_INSERT_SAMPLES = 5

DIMENSION_TYPES = ("DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION")
_DIMTYPE_NAMES = {
    0: "linear",
    1: "aligned",
    2: "angular",
    3: "diameter",
    4: "radius",
    5: "angular_3p",
    6: "ordinate",
}
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏‪-‮⁦-⁩]")
_TITLE_BLOCK_RE = re.compile(
    r"(title|tblock|titleblk|border|sheet|cartouche|frame)|(^|[^a-z])tb([^a-z]|$)", re.IGNORECASE
)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def num(value: Any, precision: int = PRECISION) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    r = round(f, precision)
    return 0.0 if r == 0 else r


def point(v: Any) -> list[float | None]:
    x, y = v[0], v[1]
    z = v[2] if len(v) > 2 else 0.0
    if abs(z) < 1e-12:
        return [num(x), num(y)]
    return [num(x), num(y), num(z)]


def clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    """Strip control/bidi characters and truncate. Returns (text, truncated)."""
    text = _CONTROL_RE.sub("", str(value or "")).strip()
    if len(text) > limit:
        return text[:limit] + "…", True
    return text, False


def release_label(dxfversion: str) -> str | None:
    return DWG_VERSIONS.get(dxfversion)


def layout_names(doc: Drawing) -> list[str]:
    return list(doc.layouts.names_in_taborder())


def get_layout(doc: Drawing, name: str | None):
    """Model space by default; otherwise a layout by case-insensitive name."""
    if not name or name.lower() in ("model", "modelspace", "model space"):
        return doc.modelspace()
    for candidate in layout_names(doc):
        if candidate.lower() == name.lower():
            return doc.layouts.get(candidate)
    raise InvalidArgumentError(
        f"Layout '{clean_text(name, 80)[0]}' was not found. Available layouts: {', '.join(layout_names(doc))}."
    )


def iter_layout_entities(doc: Drawing) -> Iterator[tuple[str, DXFGraphic]]:
    """Every entity in model space and all paper-space layouts, with its layout name."""
    for name in layout_names(doc):
        layout = doc.layouts.get(name)
        for entity in layout:
            yield name, entity


def entity_layer(entity: DXFGraphic) -> str:
    return entity.dxf.get("layer", "0")


def _polyline_length(points: list[Any]) -> float:
    return sum(points[i].distance(points[i + 1]) for i in range(len(points) - 1))


def _shoelace(points: list[Any]) -> float:
    total = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i][0], points[i][1]
        x2, y2 = points[(i + 1) % n][0], points[(i + 1) % n][1]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _flatten_distance(points: Iterable[Any]) -> float:
    pts = list(points)
    if not pts:
        return 0.01
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    size = max(max(xs) - min(xs), max(ys) - min(ys), 1e-9)
    return max(size * 1e-5, 1e-9)


# --------------------------------------------------------------------------- #
# Dynamic blocks
# --------------------------------------------------------------------------- #
def dynamic_block_names(doc: Drawing) -> dict[str, str]:
    """Map anonymous '*U' block names to the dynamic block they are an instance of.

    AutoCAD stores the link as XDATA 'AcDbBlockRepBTag' on the anonymous block record,
    pointing (group code 1005) at the original block record's handle.
    """
    mapping: dict[str, str] = {}
    for record in doc.block_records:
        name = record.dxf.name
        if not name.upper().startswith("*U"):
            continue
        try:
            if not record.has_xdata("AcDbBlockRepBTag"):
                continue
            for tag in record.get_xdata("AcDbBlockRepBTag"):
                if tag.code == 1005:
                    original = doc.entitydb.get(str(tag.value))
                    if original is not None and original.dxftype() == "BLOCK_RECORD":
                        mapping[name] = original.dxf.name
                    break
        except Exception:  # damaged XDATA: keep the anonymous name
            continue
    return mapping


# --------------------------------------------------------------------------- #
# Summary
# --------------------------------------------------------------------------- #
def drawing_summary(doc: Drawing) -> dict[str, Any]:
    msp = doc.modelspace()
    counts = Counter(e.dxftype() for e in msp)
    paperspace = []
    for name in layout_names(doc):
        layout = doc.layouts.get(name)
        if layout.is_modelspace:
            continue
        paperspace.append(
            {"name": clean_text(name, MAX_SHORT_TEXT_CHARS)[0], "entity_count": len(layout),
             "viewport_count": _viewport_count(layout)}
        )

    named_blocks = 0
    anonymous_blocks = 0
    for block in doc.blocks:
        if block.is_any_layout:
            continue
        if block.block is not None and block.block.is_anonymous:
            anonymous_blocks += 1
        else:
            named_blocks += 1

    return {
        "dxf_version": doc.dxfversion,
        "release": release_label(doc.dxfversion),
        "units": drawing_units(doc),
        "extents": drawing_extents(doc),
        "layer_count": len(doc.layers),
        "block_count": named_blocks,
        "anonymous_block_count": anonymous_blocks,
        "modelspace_entity_count": len(msp),
        "entity_counts": dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "paperspace_layouts": paperspace,
        "xrefs": external_references(doc) or None,
    }


def _viewport_count(layout: Any) -> int:
    # Viewport id 1 is the paper-space sheet itself, not a view into model space.
    return sum(1 for v in layout.query("VIEWPORT") if v.dxf.get("id", 0) != 1)


def external_references(doc: Drawing) -> list[dict[str, Any]]:
    """Attached external references (xrefs). CADBridge never opens them."""
    inserts: Counter[str] = Counter()
    for _, entity in iter_layout_entities(doc):
        if entity.dxftype() == "INSERT":
            inserts[entity.dxf.name] += 1
    refs = []
    for block in doc.blocks:
        record = block.block
        if record is None or not record.is_xref:
            continue
        refs.append(
            {
                "name": clean_text(block.name, MAX_SHORT_TEXT_CHARS)[0],
                "path": clean_text(record.dxf.get("xref_path", ""), MAX_SHORT_TEXT_CHARS)[0],
                "overlay": bool(record.is_xref_overlay),
                "insert_count": inserts.get(block.name, 0),
            }
        )
    return refs


def proxy_entity_count(doc: Drawing) -> int:
    return sum(1 for _, e in iter_layout_entities(doc) if e.dxftype() == "ACAD_PROXY_ENTITY")


def document_warnings(doc: Drawing) -> list[dict[str, str]]:
    """Facts about the drawing that limit how far its data can be trusted or is complete."""
    warnings: list[dict[str, str]] = []
    if not int(doc.units or 0):
        warnings.append(
            {
                "code": "units_not_set",
                "message": "The drawing's units are not set ($INSUNITS=0): lengths and areas are in unspecified "
                "drawing units. Confirm the unit (mm, m, inches...) before quoting sizes.",
            }
        )
    refs = external_references(doc)
    if refs:
        names = ", ".join(r["name"] for r in refs[:5]) + ("..." if len(refs) > 5 else "")
        warnings.append(
            {
                "code": "xrefs_not_loaded",
                "message": f"{len(refs)} external reference(s) are attached ({names}). CADBridge does not open "
                "xrefs, so their geometry, text and blocks are not included in any result.",
            }
        )
    proxies = proxy_entity_count(doc)
    if proxies:
        warnings.append(
            {
                "code": "proxy_entities",
                "message": f"{proxies} proxy object(s) made by AutoCAD add-ons (for example Civil 3D or "
                "Architecture) cannot be read; their geometry and text are missing from results.",
            }
        )
    return warnings


def drawing_units(doc: Drawing) -> dict[str, Any]:
    code = int(doc.units or 0)
    try:
        unit_name = ezunits.unit_name(code) if code else "Unitless"
    except Exception:
        unit_name = f"Unknown ({code})"
    measurement_raw = doc.header.get("$MEASUREMENT", None)
    measurement = {0: "imperial", 1: "metric"}.get(measurement_raw) if measurement_raw is not None else None
    return {"code": code, "name": unit_name, "measurement": measurement}


def drawing_extents(doc: Drawing) -> dict[str, Any] | None:
    msp = doc.modelspace()
    try:
        ext = bbox.extents(msp, fast=True)
        if ext.has_data:
            return _extents_dict(ext.extmin, ext.extmax, "computed")
    except Exception:
        pass
    try:
        extmin, extmax = doc.header.get("$EXTMIN"), doc.header.get("$EXTMAX")
        if extmin is not None and extmax is not None and extmin[0] <= extmax[0] and abs(extmax[0]) < 1e19:
            return _extents_dict(extmin, extmax, "header")
    except Exception:
        pass
    return None


def _extents_dict(extmin: Any, extmax: Any, source: str) -> dict[str, Any]:
    return {
        "min": point(extmin),
        "max": point(extmax),
        "width": num(extmax[0] - extmin[0]),
        "height": num(extmax[1] - extmin[1]),
        "source": source,
    }


# --------------------------------------------------------------------------- #
# Layers
# --------------------------------------------------------------------------- #
def layer_table(doc: Drawing) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter(entity_layer(e).lower() for _, e in iter_layout_entities(doc))
    names: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    for layer in doc.layers:
        name = layer.dxf.name
        names[name.lower()] = name
        rgb = layer.rgb
        rows.append(
            {
                "name": clean_text(name, MAX_SHORT_TEXT_CHARS)[0],
                "color": layer.color,
                "true_color": "#{:02x}{:02x}{:02x}".format(*rgb) if rgb else None,
                "linetype": layer.dxf.get("linetype", "Continuous"),
                "on": layer.is_on(),
                "frozen": layer.is_frozen(),
                "locked": layer.is_locked(),
                "plot": bool(layer.dxf.get("plot", 1)),
                "entity_count": counts.get(name.lower(), 0),
                "defined": True,
            }
        )
    for key, count in counts.items():
        if key not in names:  # entities can reference layers missing from the table
            rows.append(
                {
                    "name": clean_text(key, MAX_SHORT_TEXT_CHARS)[0],
                    "color": 7,
                    "linetype": "Continuous",
                    "on": True,
                    "frozen": False,
                    "locked": False,
                    "plot": True,
                    "entity_count": count,
                    "defined": False,
                }
            )
    rows.sort(key=lambda r: r["name"].lower())
    return rows


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #
def _plain(entity: DXFGraphic) -> str:
    try:
        return entity.plain_text()  # TEXT, MTEXT, ATTRIB, ATTDEF all support this
    except Exception:
        return str(entity.dxf.get("text", ""))


def _text_record(entity: DXFGraphic, *, layout: str | None, block: str | None) -> dict[str, Any]:
    kind = entity.dxftype()
    text, truncated = clean_text(_plain(entity))
    record: dict[str, Any] = {
        "handle": entity.dxf.handle,
        "type": kind,
        "text": text,
        "layer": entity_layer(entity),
        "layout": layout,
        "block": block,
        "position": point(entity.dxf.insert) if entity.dxf.hasattr("insert") else None,
        "height": num(entity.dxf.get("char_height" if kind == "MTEXT" else "height", None)),
    }
    if kind in ("ATTRIB", "ATTDEF"):
        record["tag"] = clean_text(entity.dxf.get("tag", ""), MAX_SHORT_TEXT_CHARS)[0]
    if truncated:
        record["truncated"] = True
    return record


def text_items(doc: Drawing, *, include_block_definitions: bool = False) -> list[dict[str, Any]]:
    dyn = dynamic_block_names(doc)
    items: list[dict[str, Any]] = []
    for layout_name, entity in iter_layout_entities(doc):
        kind = entity.dxftype()
        if kind in ("TEXT", "MTEXT"):
            items.append(_text_record(entity, layout=layout_name, block=None))
        elif kind == "INSERT":
            block_name = dyn.get(entity.dxf.name, entity.dxf.name)
            for attrib in entity.attribs:
                items.append(_text_record(attrib, layout=layout_name, block=block_name))
        elif kind == "MULTILEADER":
            record = _multileader_text(entity, layout_name)
            if record:
                items.append(record)
    if include_block_definitions:
        for block in doc.blocks:
            if block.is_any_layout or (block.block is not None and block.block.is_anonymous):
                continue
            for entity in block:
                if entity.dxftype() in ("TEXT", "MTEXT", "ATTDEF"):
                    items.append(_text_record(entity, layout=None, block=block.name))
    return items


def _multileader_text(entity: DXFGraphic, layout: str) -> dict[str, Any] | None:
    try:
        mtext = entity.context.mtext
        if mtext is None or not mtext.default_content:
            return None
        from ezdxf.tools.text import plain_mtext

        text, truncated = clean_text(plain_mtext(mtext.default_content))
        record = {
            "handle": entity.dxf.handle,
            "type": "MULTILEADER",
            "text": text,
            "layer": entity_layer(entity),
            "layout": layout,
            "position": point(mtext.insert),
            "height": num(mtext.char_height),
        }
        if truncated:
            record["truncated"] = True
        return record
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Blocks
# --------------------------------------------------------------------------- #
def looks_like_title_block(name: str, tags: list[str], by_layout: dict[str, int], model_name: str) -> bool:
    if _TITLE_BLOCK_RE.search(name):
        return True
    in_paperspace = any(layout != model_name for layout in by_layout)
    return in_paperspace and len(tags) >= 3


def block_stats(doc: Drawing, *, include_anonymous: bool = False) -> list[dict[str, Any]]:
    dyn = dynamic_block_names(doc)
    model_name = doc.modelspace().name

    by_layout: dict[str, Counter[str]] = defaultdict(Counter)
    dynamic_instances: Counter[str] = Counter()
    samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    attributed_inserts: Counter[str] = Counter()
    for layout_name, entity in iter_layout_entities(doc):
        if entity.dxftype() != "INSERT":
            continue
        raw = entity.dxf.name
        name = dyn.get(raw, raw)
        by_layout[name][layout_name] += 1
        if raw != name:
            dynamic_instances[name] += 1
        attribs = list(entity.attribs)
        if attribs:
            attributed_inserts[name] += 1
            if len(samples[name]) < MAX_INSERT_SAMPLES:
                samples[name].append(
                    {
                        "layout": layout_name,
                        "handle": entity.dxf.handle,
                        "layer": entity_layer(entity),
                        "position": point(entity.dxf.insert),
                        "attributes": {
                            clean_text(a.dxf.get("tag", ""), MAX_SHORT_TEXT_CHARS)[0]: clean_text(
                                _plain(a), MAX_SHORT_TEXT_CHARS
                            )[0]
                            for a in attribs
                        },
                    }
                )

    nested: Counter[str] = Counter()
    for block in doc.blocks:
        if block.is_any_layout:
            continue
        for entity in block:
            if entity.dxftype() == "INSERT":
                nested[dyn.get(entity.dxf.name, entity.dxf.name)] += 1
    effective = effective_block_counts(doc, dyn)

    rows: list[dict[str, Any]] = []
    for block in doc.blocks:
        if block.is_any_layout:
            continue
        name = block.name
        anonymous = block.block is not None and block.block.is_anonymous
        if anonymous and (name in dyn or not include_anonymous):
            continue  # dynamic-block instances are counted under their dynamic block's name
        tags = [clean_text(e.dxf.get("tag", ""), MAX_SHORT_TEXT_CHARS)[0] for e in block if e.dxftype() == "ATTDEF"]
        layouts = dict(by_layout.get(name, {}))
        row: dict[str, Any] = {
            "name": clean_text(name, MAX_SHORT_TEXT_CHARS)[0],
            "insert_count": sum(layouts.values()),
            "insert_count_by_layout": layouts,
            "nested_insert_count": nested.get(name, 0),
            "effective_count": sum(effective.get(name, {}).values()),
            "effective_count_by_layout": dict(effective.get(name, {})),
            "entity_count": len(block),
            "attribute_tags": tags,
            "likely_title_block": looks_like_title_block(name, tags, layouts, model_name),
            "anonymous": anonymous,
        }
        if dynamic_instances.get(name):
            row["dynamic_instance_count"] = dynamic_instances[name]
        if block.block is not None and block.block.is_xref:
            row["xref_path"] = clean_text(block.block.dxf.get("xref_path", ""), MAX_SHORT_TEXT_CHARS)[0]
        if samples.get(name):
            row["insert_samples"] = samples[name]
            if attributed_inserts[name] > len(samples[name]):
                row["insert_samples_truncated"] = True
        rows.append(row)
    rows.sort(key=lambda r: (-r["effective_count"], -r["insert_count"], r["name"].lower()))
    return rows


MAX_NESTING_DEPTH = 32


def _insert_multiplicity(entity: DXFGraphic) -> int:
    try:
        return max(1, int(entity.mcount))  # MINSERT arrays place rows x columns copies
    except Exception:
        return 1


def effective_block_counts(doc: Drawing, dyn: dict[str, str] | None = None) -> dict[str, Counter[str]]:
    """How many times each block actually appears in each layout.

    Counts direct inserts, MINSERT array copies, and copies reached through other blocks
    (a DOOR inside a UNIT block that is inserted 4 times counts 4 times). Dynamic-block
    instances are reported under the dynamic block's name. Xref content is not included.
    """
    dyn = dyn if dyn is not None else dynamic_block_names(doc)
    direct: dict[str, Counter[str]] = defaultdict(Counter)  # raw block name -> layout -> copies
    for layout_name, entity in iter_layout_entities(doc):
        if entity.dxftype() == "INSERT":
            direct[entity.dxf.name][layout_name] += _insert_multiplicity(entity)
    parents: dict[str, Counter[str]] = defaultdict(Counter)  # child raw name -> parent raw name -> copies
    for block in doc.blocks:
        if block.is_any_layout:
            continue
        for entity in block:
            if entity.dxftype() == "INSERT":
                parents[entity.dxf.name][block.name] += _insert_multiplicity(entity)

    memo: dict[str, Counter[str]] = {}

    def resolve(raw: str, depth: int, visiting: frozenset[str]) -> Counter[str]:
        if raw in memo:
            return memo[raw]
        total: Counter[str] = Counter(direct.get(raw, {}))
        if depth < MAX_NESTING_DEPTH:
            for parent, copies in parents.get(raw, {}).items():
                if parent in visiting:  # circular block references are invalid; ignore the loop
                    continue
                for layout, count in resolve(parent, depth + 1, visiting | {raw}).items():
                    total[layout] += count * copies
        if not visiting:
            memo[raw] = total
        return total

    result: dict[str, Counter[str]] = defaultdict(Counter)
    for raw in set(direct) | set(parents):
        counts = resolve(raw, 0, frozenset())
        if counts:
            result[dyn.get(raw, raw)].update(counts)
    return result


# --------------------------------------------------------------------------- #
# Entities
# --------------------------------------------------------------------------- #
def parse_entity_types(value: str | None) -> set[str] | None:
    if not value:
        return None
    types = {part.strip().upper() for part in value.split(",") if part.strip()}
    return types or None


def select_entities(
    doc: Drawing, *, layout: str | None, layer: str | None, entity_types: set[str] | None
) -> list[DXFGraphic]:
    space = get_layout(doc, layout)
    layer_key = layer.lower() if layer else None
    selected = []
    for entity in space:
        if entity_types and entity.dxftype() not in entity_types:
            continue
        if layer_key and entity_layer(entity).lower() != layer_key:
            continue
        selected.append(entity)
    return selected


def entity_record(entity: DXFGraphic, dyn: dict[str, str]) -> dict[str, Any]:
    record: dict[str, Any] = {"handle": entity.dxf.handle, "type": entity.dxftype(), "layer": entity_layer(entity)}
    try:
        record.update(_geometry(entity, dyn))
    except Exception:
        record["geometry_unavailable"] = True
    return record


def _poly_record(entity: DXFGraphic, points: list[Any], closed: bool) -> dict[str, Any]:
    record: dict[str, Any] = {
        "closed": closed,
        "vertex_count": len(points),
        "vertices": [point(p) for p in points[:MAX_VERTICES]],
    }
    if len(points) > MAX_VERTICES:
        record["vertices_truncated"] = True
    try:
        flat = list(ezpath.make_path(entity).flattening(_flatten_distance(points)))
    except Exception:
        flat = list(points) + ([points[0]] if closed and points else [])
    if len(flat) > 1:
        record["length"] = num(_polyline_length(flat))
        if closed and len(flat) > 2:
            record["area"] = num(_shoelace(flat))
    return record


def _geometry(entity: DXFGraphic, dyn: dict[str, str]) -> dict[str, Any]:
    kind = entity.dxftype()
    dxf = entity.dxf
    if kind == "LINE":
        return {"start": point(dxf.start), "end": point(dxf.end), "length": num(dxf.start.distance(dxf.end))}
    if kind == "LWPOLYLINE":
        return _poly_record(entity, list(entity.vertices_in_wcs()), bool(entity.closed))
    if kind == "POLYLINE":
        if entity.is_2d_polyline or entity.is_3d_polyline:
            return _poly_record(entity, list(entity.points_in_wcs()), bool(entity.is_closed))
        subtype = "polyface" if entity.is_poly_face_mesh else "mesh"
        return {"subtype": subtype, "vertex_count": len(entity.vertices)}
    if kind == "CIRCLE":
        r = float(dxf.radius)
        return {
            "center": point(entity.ocs().to_wcs(dxf.center)),
            "radius": num(r),
            "length": num(2 * math.pi * r),
            "area": num(math.pi * r * r),
        }
    if kind == "ARC":
        r = float(dxf.radius)
        span = (float(dxf.end_angle) - float(dxf.start_angle)) % 360.0 or 360.0
        return {
            "center": point(entity.ocs().to_wcs(dxf.center)),
            "radius": num(r),
            "start_angle": num(dxf.start_angle),
            "end_angle": num(dxf.end_angle),
            "length": num(r * math.radians(span)),
        }
    if kind == "ELLIPSE":
        major = dxf.major_axis
        ratio = float(dxf.ratio)
        a = major.magnitude
        span = (float(dxf.end_param) - float(dxf.start_param)) % math.tau or math.tau
        record = {
            "center": point(dxf.center),
            "major_axis": point(major),
            "ratio": num(ratio),
            "start_param": num(dxf.start_param),
            "end_param": num(dxf.end_param),
        }
        flat = list(entity.flattening(max(a * 1e-5, 1e-9)))
        if len(flat) > 1:
            record["length"] = num(_polyline_length(flat))
        if abs(span - math.tau) < 1e-9:
            record["area"] = num(math.pi * a * a * ratio)
        return record
    if kind == "SPLINE":
        record = {
            "degree": dxf.get("degree", 3),
            "closed": bool(entity.closed),
            "control_point_count": len(entity.control_points),
            "fit_point_count": len(entity.fit_points),
        }
        pts = list(entity.control_points) or list(entity.fit_points)
        flat = list(entity.flattening(_flatten_distance(pts)))
        if len(flat) > 1:
            record["length"] = num(_polyline_length(flat))
            record["start"] = point(flat[0])
            record["end"] = point(flat[-1])
        return record
    if kind == "POINT":
        return {"location": point(dxf.location)}
    if kind in ("TEXT", "MTEXT"):
        text, truncated = clean_text(_plain(entity), MAX_SHORT_TEXT_CHARS)
        record = {
            "position": point(dxf.insert),
            "text": text,
            "height": num(dxf.get("char_height" if kind == "MTEXT" else "height", None)),
        }
        if truncated:
            record["text_truncated"] = True
        return record
    if kind == "INSERT":
        raw = dxf.name
        record = {
            "block": dyn.get(raw, raw),
            "position": point(dxf.insert),
            "rotation": num(dxf.get("rotation", 0.0)),
            "scale": [num(dxf.get("xscale", 1.0)), num(dxf.get("yscale", 1.0)), num(dxf.get("zscale", 1.0))],
            "attribute_count": len(entity.attribs),
        }
        if raw in dyn:
            record["anonymous_block"] = raw
        return record
    if kind == "HATCH":
        return {
            "pattern": dxf.get("pattern_name", ""),
            "solid": bool(dxf.get("solid_fill", 0)),
            "boundary_path_count": len(entity.paths),
        }
    if kind in DIMENSION_TYPES:
        return {"dimtype": _dimension_kind(entity), "measurement": _dimension_measurement(entity)}
    if kind in ("3DFACE", "SOLID", "TRACE"):
        return {"vertices": [point(v) for v in entity.wcs_vertices()]}
    if kind == "LEADER":
        vertices = list(entity.vertices)
        record = {"vertex_count": len(vertices), "vertices": [point(v) for v in vertices[:MAX_VERTICES]]}
        if len(vertices) > MAX_VERTICES:
            record["vertices_truncated"] = True
        return record
    if kind in ("XLINE", "RAY"):
        return {"start": point(dxf.start), "direction": point(dxf.unit_vector)}
    if kind in ("IMAGE", "UNDERLAY", "PDFUNDERLAY", "DWFUNDERLAY", "DGNUNDERLAY"):
        return {"position": point(dxf.insert)}
    return {}


# --------------------------------------------------------------------------- #
# Dimensions
# --------------------------------------------------------------------------- #
def _dimension_kind(entity: DXFGraphic) -> str:
    kind = entity.dxftype()
    if kind == "ARC_DIMENSION":
        return "arc"
    if kind == "LARGE_RADIAL_DIMENSION":
        return "large_radial"
    code = entity.dimtype
    return _DIMTYPE_NAMES.get(code, f"type_{code}")


def _dimension_measurement(entity: DXFGraphic) -> float | None:
    try:
        value = entity.get_measurement()
    except Exception:
        value = entity.dxf.get("actual_measurement", None)
    if value is None:
        return None
    if hasattr(value, "x"):  # ordinate dimensions return a vector
        x_type = bool(entity.dxf.get("dimtype", 0) & 64)
        value = value.x if x_type else value.y
    return num(value, 6)


def _rendered_text(doc: Drawing, entity: DXFGraphic) -> str | None:
    """The text AutoCAD actually displays, read from the dimension's geometry block."""
    name = entity.dxf.get("geometry", None)
    if not name:
        return None
    block = doc.blocks.get(name)
    if block is None:
        return None
    for child in block:
        if child.dxftype() in ("MTEXT", "TEXT"):
            return clean_text(_plain(child), MAX_SHORT_TEXT_CHARS)[0]
    return None


def _formatted_measurement(entity: DXFGraphic, kind: str, value: float | None) -> str | None:
    if value is None:
        return None
    try:
        override = entity.override()
        decimals = int(override.get("dimadec" if kind in ("angular", "angular_3p") else "dimdec", 2))
        factor = float(override.get("dimlfac", 1.0)) if kind not in ("angular", "angular_3p") else 1.0
    except Exception:
        decimals, factor = 2, 1.0
    decimals = min(max(decimals, 0), 8)
    text = f"{value * factor:.{decimals}f}"
    if kind in ("angular", "angular_3p"):
        return text + "°"
    if kind == "diameter":
        return "Ø" + text
    if kind in ("radius", "large_radial"):
        return "R" + text
    return text


def dimension_items(doc: Drawing) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for layout_name, entity in iter_layout_entities(doc):
        if entity.dxftype() not in DIMENSION_TYPES:
            continue
        kind = _dimension_kind(entity)
        measurement = _dimension_measurement(entity)
        raw_override = entity.dxf.get("text", "")
        override: str | None = None
        if raw_override not in ("", "<>"):
            override = clean_text(raw_override, MAX_SHORT_TEXT_CHARS)[0] if raw_override.strip() else ""
        displayed = _rendered_text(doc, entity)
        displayed_source = "drawing"
        if displayed is None:
            displayed_source = "computed"
            formatted = _formatted_measurement(entity, kind, measurement)
            if override is None:
                displayed = formatted
            elif "<>" in override:
                displayed = override.replace("<>", formatted or "")
            else:
                displayed = override
        points = {}
        for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "text_midpoint"):
            if entity.dxf.hasattr(attr):
                points[attr] = point(entity.dxf.get(attr))
        items.append(
            {
                "handle": entity.dxf.handle,
                "dimtype": kind,
                "measurement": measurement,
                "text_override": override,
                "displayed_text": displayed,
                "displayed_text_source": displayed_source,
                "layer": entity_layer(entity),
                "layout": layout_name,
                "dimstyle": entity.dxf.get("dimstyle", "Standard"),
                "points": points,
            }
        )
    return items
