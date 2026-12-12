"""Every MCP tool, called through a real MCP client session (in-process)."""

from __future__ import annotations

import base64

import pytest

from cadbridge.samples import SAMPLE_INJECTION_TEXT
from cadbridge.tools import TOOL_NAMES
from tests.conftest import call, error_text, make_settings

pytestmark = pytest.mark.anyio

SITE = "Site-Plan-A.dxf"


async def test_tool_list_and_read_only_annotations(client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == set(TOOL_NAMES)
    for tool in tools.values():
        ann = tool.annotations
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False
        assert ann.idempotent_hint is True
        assert tool.description
        provider = tool.input_schema["properties"]["provider"]
        allowed = provider.get("enum") or [provider.get("const")]
        assert allowed == ["local"] and provider["default"] == "local"
        if tool.name != "render_preview":
            assert tool.output_schema is not None, tool.name
    assert "file_id" in tools["get_drawing_summary"].input_schema["required"]


async def test_list_drawings(client) -> None:
    _, data = await call(client, "list_drawings")
    assert [i["name"] for i in data["items"]] == ["Grid-Many.dxf", "Old-Survey.dwg", "Site-Plan-A.dxf"]
    assert data["total"] == 3 and data["has_more"] is False
    item = data["items"][2]
    assert set(item) >= {"id", "name", "path", "size", "modified_time", "format"}

    _, data = await call(client, "list_drawings", {"recursive": True})
    assert "plans/Level-2.dxf" in [i["id"] for i in data["items"]]
    assert "notes.txt" not in [i["name"] for i in data["items"]]

    _, data = await call(client, "list_drawings", {"recursive": True, "name_contains": "LEVEL"})
    assert [i["id"] for i in data["items"]] == ["plans/Level-2.dxf"]

    _, data = await call(client, "list_drawings", {"folder": "plans"})
    assert data["folder"] == "plans" and data["total"] == 1


async def test_list_drawings_errors_and_empty(client) -> None:
    result, _ = await call(client, "list_drawings", {"folder": "../.."})
    assert "may not contain '..'" in error_text(result)
    result, _ = await call(client, "list_drawings", {"folder": "nope"})
    assert "Folder not found" in error_text(result)
    _, data = await call(client, "list_drawings", {"name_contains": "zzz"})
    assert data["total"] == 0 and "recursive=true" in data["note"]


async def test_get_drawing_summary(client) -> None:
    _, data = await call(client, "get_drawing_summary", {"file_id": SITE})
    assert {k: data["file"][k] for k in ("provider", "id", "name", "path")} == {"provider": "local", "id": SITE, "name": SITE, "path": SITE}
    assert data["file"]["version"] and data["file"]["modified_time"]
    assert data["dxf_version"] == "AC1032"
    assert data["release"] == "AutoCAD 2018 or later"
    assert data["units"] == {"code": 6, "name": "Meters", "measurement": "metric"}
    assert data["layer_count"] == 10
    assert data["entity_counts"]["LINE"] == 4
    assert data["entity_counts"]["INSERT"] == 5
    assert data["entity_counts"]["DIMENSION"] == 4
    assert data["modelspace_entity_count"] == sum(data["entity_counts"].values())
    assert data["paperspace_layouts"] == [{"name": "Layout1", "entity_count": 1}]
    assert data["block_count"] >= 3  # DOOR, DOOR-DYNAMIC, TITLEBLOCK (+ arrow blocks)
    ext = data["extents"]
    assert ext["source"] == "computed" and ext["min"][0] <= 0 and ext["max"][1] >= 10
    assert data["source_format"] == "dxf"


async def test_list_layers(client) -> None:
    _, data = await call(client, "list_layers", {"file_id": SITE})
    layers = {layer["name"]: layer for layer in data["items"]}
    assert layers["WALLS"]["entity_count"] == 7
    assert layers["WALLS"]["color"] == 1 and layers["WALLS"]["true_color"] == "#c81e1e"
    assert layers["DOORS"]["entity_count"] == 5
    assert layers["HIDDEN"]["on"] is False
    assert layers["FROZEN"]["frozen"] is True
    assert layers["LOCKED"]["locked"] is True
    assert layers["TITLE"]["entity_count"] == 1  # the paper-space title block counts too
    assert all(layer["defined"] for layer in data["items"])


async def test_extract_text(client) -> None:
    _, data = await call(client, "extract_text", {"file_id": SITE})
    texts = [i["text"] for i in data["items"]]
    assert "LIVING ROOM" in texts
    assert "Kitchen\nArea 12 m²" in texts
    assert "Bellchar" in texts  # control characters stripped
    # Drawing content that looks like an instruction is returned as plain data.
    assert SAMPLE_INJECTION_TEXT in texts
    attribs = {i["tag"]: i["text"] for i in data["items"] if i["type"] == "ATTRIB"}
    assert attribs == {"SHEET": "A-101", "TITLE": "Site Plan", "DRAWN_BY": "J. Doe", "DATE": "2026-01-15"}
    sheet = next(i for i in data["items"] if i.get("tag") == "SHEET")
    assert sheet["layout"] == "Layout1" and sheet["block"] == "TITLEBLOCK"
    living = next(i for i in data["items"] if i["text"] == "LIVING ROOM")
    assert living["position"] == [3.0, 3.0] and living["layer"] == "TEXT"


async def test_extract_text_filters(client) -> None:
    _, data = await call(client, "extract_text", {"file_id": SITE, "layer": "hidden"})
    assert [i["text"] for i in data["items"]] == ["Hidden note"]
    _, data = await call(client, "extract_text", {"file_id": SITE, "contains": "KITCHEN"})
    assert len(data["items"]) == 1 and data["filters"]["contains"] == "KITCHEN"
    _, data = await call(client, "extract_text", {"file_id": SITE, "contains": "drawn_by"})  # matches tag
    assert [i["text"] for i in data["items"]] == ["J. Doe"]
    _, data = await call(client, "extract_text", {"file_id": SITE, "include_block_definitions": True})
    texts = [i["text"] for i in data["items"]]
    assert "CADBridge Sample Co." in texts
    assert any(i["type"] == "ATTDEF" and i["tag"] == "SHEET" for i in data["items"])


async def test_extract_text_tool_warns_about_untrusted_content(client) -> None:
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert "untrusted" in tools["extract_text"].description


async def test_list_blocks(client) -> None:
    _, data = await call(client, "list_blocks", {"file_id": SITE})
    blocks = {b["name"]: b for b in data["items"]}
    assert blocks["DOOR"]["insert_count"] == 3
    assert blocks["DOOR"]["insert_count_by_layout"] == {"Model": 3}
    assert blocks["DOOR-DYNAMIC"]["insert_count"] == 2
    assert blocks["DOOR-DYNAMIC"]["dynamic_instance_count"] == 2
    title = blocks["TITLEBLOCK"]
    assert title["likely_title_block"] is True
    assert title["attribute_tags"] == ["SHEET", "TITLE", "DRAWN_BY", "DATE"]
    assert title["insert_samples"][0]["attributes"]["TITLE"] == "Site Plan"
    assert not any(name.startswith("*") for name in blocks)
    assert data["items"][0]["name"] == "DOOR"  # sorted by insert count

    _, data = await call(client, "list_blocks", {"file_id": SITE, "include_anonymous": True})
    names = [b["name"] for b in data["items"]]
    assert any(n.startswith("*D") for n in names)
    assert not any(n.startswith("*U") for n in names)  # dynamic instances stay folded into DOOR-DYNAMIC

    _, data = await call(client, "list_blocks", {"file_id": SITE, "name_contains": "door"})
    assert {b["name"] for b in data["items"]} == {"DOOR", "DOOR-DYNAMIC"}


async def test_get_entities_geometry(client) -> None:
    _, data = await call(client, "get_entities", {"file_id": SITE, "entity_type": "line"})
    assert data["total"] == 4 and data["filters"]["entity_type"] == "LINE"
    assert data["items"][0] == {
        "handle": data["items"][0]["handle"],
        "type": "LINE",
        "layer": "WALLS",
        "start": [0.0, 0.0],
        "end": [20.0, 0.0],
        "length": 20.0,
    }
    _, data = await call(client, "get_entities", {"file_id": SITE, "entity_type": "LWPOLYLINE,CIRCLE,ARC"})
    by_type = {i["type"]: i for i in data["items"]}
    assert by_type["LWPOLYLINE"]["area"] == 20.0 and by_type["LWPOLYLINE"]["length"] == 18.0
    assert by_type["LWPOLYLINE"]["closed"] is True and by_type["LWPOLYLINE"]["vertex_count"] == 4
    assert by_type["CIRCLE"]["radius"] == 0.5 and by_type["CIRCLE"]["area"] == pytest.approx(0.7854)
    assert by_type["ARC"]["length"] == pytest.approx(3.1416)

    _, data = await call(client, "get_entities", {"file_id": SITE, "entity_type": "INSERT", "layer": "doors"})
    assert data["total"] == 5
    assert {i["block"] for i in data["items"]} == {"DOOR", "DOOR-DYNAMIC"}


async def test_get_entities_layout(client) -> None:
    _, data = await call(client, "get_entities", {"file_id": SITE, "layout": "layout1"})
    assert data["filters"]["layout"] == "Layout1"
    assert [i["type"] for i in data["items"]] == ["INSERT"]
    assert data["items"][0]["attribute_count"] == 4
    result, _ = await call(client, "get_entities", {"file_id": SITE, "layout": "Nope"})
    assert "Available layouts: Model, Layout1" in error_text(result)


async def test_get_dimensions(client) -> None:
    _, data = await call(client, "get_dimensions", {"file_id": SITE})
    assert data["total"] == 4 and data["units"]["name"] == "Meters"
    dims = data["items"]
    first = dims[0]
    assert first["measurement"] == 20.0 and "text_override" not in first
    assert first["displayed_text"] and first["dimstyle"]
    typ = next(d for d in dims if d.get("text_override") == "<> TYP")
    assert typ["measurement"] == 10.0 and typ["displayed_text"].endswith(" TYP")
    varies = next(d for d in dims if d.get("text_override") == "VARIES")
    assert varies["displayed_text"] == "VARIES"
    radius = next(d for d in dims if d["dimtype"] == "radius")
    assert radius["measurement"] == 0.5
    assert {"defpoint", "text_midpoint"} <= set(radius["points"])

    _, data = await call(client, "get_dimensions", {"file_id": SITE, "layer": "WALLS"})
    assert data["total"] == 0


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


async def test_render_preview(client) -> None:
    result = await client.call_tool("render_preview", {"file_id": SITE, "max_size": 800})
    assert not result.is_error
    image = next(c for c in result.content if c.type == "image")
    assert image.mime_type == "image/png"
    width, height = _png_size(base64.b64decode(image.data))
    assert max(width, height) == 800

    result = await client.call_tool("render_preview", {"file_id": SITE, "max_size": 50_000})
    image = next(c for c in result.content if c.type == "image")
    assert max(_png_size(base64.b64decode(image.data))) <= 2000


async def test_render_preview_layers(client) -> None:
    result, data = await call(client, "render_preview", {"file_id": SITE, "layers": ["walls", "NoSuchLayer"]})
    assert not result.is_error
    assert data["layers"] == ["WALLS"] and data["missing_layers"] == ["NoSuchLayer"]
    result, _ = await call(client, "render_preview", {"file_id": SITE, "layers": ["NoSuchLayer"]})
    assert "None of the requested layers" in error_text(result)
    result, data = await call(client, "render_preview", {"file_id": SITE, "layout": "Layout1"})
    assert data["layout"] == "Layout1"


@pytest.mark.parametrize("tool", [t for t in TOOL_NAMES if t != "list_drawings"])
async def test_every_file_tool_blocks_traversal(client, tool: str) -> None:
    result, _ = await call(client, tool, {"file_id": "../outside.dxf"})
    assert "File not found" in error_text(result)


async def test_friendly_errors(client) -> None:
    result, _ = await call(client, "get_drawing_summary", {"file_id": "notes.txt"})
    assert "Only .dwg and .dxf" in error_text(result)
    result, _ = await call(client, "get_drawing_summary", {"file_id": "Old-Survey.dwg"})
    assert "DWG_CONVERTER=none" in error_text(result)
    result, _ = await call(client, "list_layers", {"file_id": SITE, "provider": "gdrive"})
    assert result.is_error  # not an allowed enum value on this server


async def test_file_too_large(tmp_path, sample_root) -> None:
    from mcp import Client

    from cadbridge.server import build_mcp, build_service

    settings = make_settings(tmp_path, sample_root, max_file_size_mb=0.01)
    async with Client(build_mcp(settings, build_service(settings))) as client:
        result, _ = await call(client, "get_drawing_summary", {"file_id": SITE})
        assert "too large" in error_text(result) and "MAX_FILE_SIZE_MB" in error_text(result)


async def test_invalid_dxf_is_reported(client, sample_root) -> None:
    (sample_root / "broken.dxf").write_bytes(b"this is not a drawing at all")
    result, _ = await call(client, "get_drawing_summary", {"file_id": "broken.dxf"})
    assert "could not be read as a DXF" in error_text(result)


async def test_internal_errors_are_generic(client, monkeypatch) -> None:
    from cadbridge.cad import analysis

    def boom(doc):
        raise RuntimeError("secret drawing content in exception message")

    monkeypatch.setattr(analysis, "layer_table", boom)
    result, _ = await call(client, "list_layers", {"file_id": SITE})
    text = error_text(result)
    assert "internal error" in text and "request id" in text
    assert "secret drawing content" not in text


async def test_render_falls_back_to_no_text_without_fonts(client, monkeypatch) -> None:
    from ezdxf.addons.drawing.config import TextPolicy
    from ezdxf.fonts.fonts import FontNotFoundError

    from cadbridge.cad import render

    real_draw = render._draw
    policies = []

    def no_fonts(doc, space, wanted, max_size, text_policy):
        policies.append(text_policy)
        if text_policy != TextPolicy.IGNORE:
            raise FontNotFoundError("no fonts installed")
        return real_draw(doc, space, wanted, max_size, text_policy)

    monkeypatch.setattr(render, "_draw", no_fonts)
    result, data = await call(client, "render_preview", {"file_id": SITE, "max_size": 300})
    assert not result.is_error and data["text_omitted"] is True
    assert policies == [TextPolicy.FILLING, TextPolicy.IGNORE]
    assert any(c.type == "image" for c in result.content)
