"""Tools that read one drawing: summary, layers, text, blocks, entities, dimensions."""

import asyncio
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult
from pydantic import Field

from cadbridge.cad import analysis
from cadbridge.config import Settings
from cadbridge.models import (
    DrawingSummary,
    EntityFilters,
    ExtractTextResult,
    GetDimensionsResult,
    GetEntitiesResult,
    ListBlocksResult,
    ListLayersResult,
    Recovery,
    TextFilters,
)
from cadbridge.service import DrawingService
from cadbridge.tools._common import (
    DEFAULT_LIMIT,
    UNTRUSTED_NOTE,
    FileId,
    LayerFilter,
    LayoutParam,
    Limit,
    Offset,
    annotations,
    clamp_limit,
    file_ref,
    fit_page,
    paginate,
    run_tool,
    to_result,
)


def register(server: MCPServer, service: DrawingService, settings: Settings, Provider: Any, default: str) -> None:
    budget = settings.response_max_chars

    @server.tool(
        name="get_drawing_summary",
        title="Get drawing summary",
        annotations=annotations("Get drawing summary"),
        description=(
            "Overview of one drawing: DXF/AutoCAD version, units, drawing extents, layer count, block count, "
            "entity counts by type in model space, and the paper-space layouts. A good first call for any drawing."
        ),
    )
    async def get_drawing_summary(
        ctx: Context, file_id: FileId, provider: Provider = default
    ) -> Annotated[CallToolResult, DrawingSummary]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            summary = await asyncio.to_thread(loaded.memo, "summary", lambda: analysis.drawing_summary(loaded.doc))
            recovery = (
                Recovery(errors=loaded.audit_errors, fixes=loaded.audit_fixes)
                if loaded.audit_errors or loaded.audit_fixes
                else None
            )
            info = loaded.info
            return to_result(
                DrawingSummary(
                    file=file_ref(loaded),
                    source_format=loaded.source_format,
                    size=info.size,
                    modified_time=info.modified_time.isoformat() if info.modified_time else None,
                    recovery=recovery,
                    **summary,
                )
            )

        return await run_tool("get_drawing_summary", ctx, body, provider=provider, file_id=file_id)

    @server.tool(
        name="list_layers",
        title="List layers",
        annotations=annotations("List layers"),
        description=(
            "List a drawing's layers with color, linetype, on/off, frozen and locked state, and how many entities "
            "are on each layer (model space plus all layouts). Paginated."
        ),
    )
    async def list_layers(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, ListLayersResult]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            rows = await asyncio.to_thread(loaded.memo, "layers", lambda: analysis.layer_table(loaded.doc))
            page, meta = paginate(rows, offset, limit, budget)
            return to_result(ListLayersResult(file=file_ref(loaded), items=page, **meta))

        return await run_tool("list_layers", ctx, body, provider=provider, file_id=file_id)

    @server.tool(
        name="extract_text",
        title="Extract text",
        annotations=annotations("Extract text"),
        description=(
            "Extract the text in a drawing: TEXT, MTEXT, multileader text and block attribute values (ATTRIB, "
            "e.g. title-block fields), with layer, layout and position. Filter by layer or by a substring. Set "
            "include_block_definitions to also read fixed text inside block definitions. Paginated. "
            + UNTRUSTED_NOTE
        ),
    )
    async def extract_text(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        layer: LayerFilter = None,
        contains: Annotated[
            str | None, Field(max_length=256, description="Only text containing this substring (case-insensitive).")
        ] = None,
        include_block_definitions: Annotated[
            bool, Field(description="Also include TEXT/MTEXT/ATTDEF stored inside block definitions.")
        ] = False,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, ExtractTextResult]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            items = await asyncio.to_thread(
                loaded.memo,
                ("text", include_block_definitions),
                lambda: analysis.text_items(loaded.doc, include_block_definitions=include_block_definitions),
            )
            if layer:
                key = layer.lower()
                items = [i for i in items if i["layer"].lower() == key]
            if contains:
                needle = contains.lower()
                items = [i for i in items if needle in i["text"].lower() or needle in (i.get("tag") or "").lower()]
            page, meta = paginate(items, offset, limit, budget)
            filters = TextFilters(layer=layer, contains=contains, include_block_definitions=include_block_definitions)
            return to_result(ExtractTextResult(file=file_ref(loaded), filters=filters, items=page, **meta))

        return await run_tool("extract_text", ctx, body, provider=provider, file_id=file_id)

    @server.tool(
        name="list_blocks",
        title="List blocks",
        annotations=annotations("List blocks"),
        description=(
            "List block definitions with how many times each is inserted (overall and per layout), attribute tags, "
            "and attribute values from the first few inserts, which covers title blocks. Dynamic-block instances "
            "are counted under their dynamic block's name. Sorted by insert count. Paginated. " + UNTRUSTED_NOTE
        ),
    )
    async def list_blocks(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        name_contains: Annotated[
            str | None, Field(max_length=256, description="Only blocks whose name contains this text.")
        ] = None,
        include_anonymous: Annotated[
            bool, Field(description="Include anonymous blocks (*D dimension, *U, *X hatch blocks).")
        ] = False,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, ListBlocksResult]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            rows = await asyncio.to_thread(
                loaded.memo,
                ("blocks", include_anonymous),
                lambda: analysis.block_stats(loaded.doc, include_anonymous=include_anonymous),
            )
            if name_contains:
                needle = name_contains.lower()
                rows = [r for r in rows if needle in r["name"].lower()]
            page, meta = paginate(rows, offset, limit, budget)
            return to_result(ListBlocksResult(file=file_ref(loaded), items=page, **meta))

        return await run_tool("list_blocks", ctx, body, provider=provider, file_id=file_id)

    @server.tool(
        name="get_entities",
        title="Get entities",
        annotations=annotations("Get entities"),
        description=(
            "Read entities from model space (or a layout) as compact geometry: type, layer, key coordinates, and "
            "length/area where meaningful (lines, polylines, circles, arcs, ellipses, splines), block name for "
            "inserts. Filter by layer and by entity_type (e.g. 'LINE' or 'LWPOLYLINE,CIRCLE'). Polylines list at "
            "most 50 vertices. Paginated."
        ),
    )
    async def get_entities(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        layer: LayerFilter = None,
        entity_type: Annotated[
            str | None,
            Field(max_length=256, description="DXF entity type(s), comma-separated, e.g. 'LINE,ARC'. Case-insensitive."),
        ] = None,
        layout: LayoutParam = None,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, GetEntitiesResult]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            types = analysis.parse_entity_types(entity_type)
            space = analysis.get_layout(loaded.doc, layout)
            key = ("entities", space.name, (layer or "").lower(), tuple(sorted(types)) if types else None)
            selected = await asyncio.to_thread(
                loaded.memo,
                key,
                lambda: analysis.select_entities(loaded.doc, layout=layout, layer=layer, entity_types=types),
            )
            dyn = await asyncio.to_thread(loaded.memo, "dynamic_blocks", lambda: analysis.dynamic_block_names(loaded.doc))
            capped = clamp_limit(limit)
            window = selected[offset : offset + capped]
            records = await asyncio.to_thread(lambda: [analysis.entity_record(e, dyn) for e in window])
            page, meta = fit_page(records, total=len(selected), offset=offset, limit=capped, budget=budget)
            filters = EntityFilters(layout=space.name, layer=layer, entity_type=",".join(sorted(types)) if types else None)
            return to_result(GetEntitiesResult(file=file_ref(loaded), filters=filters, items=page, **meta))

        return await run_tool("get_entities", ctx, body, provider=provider, file_id=file_id)

    @server.tool(
        name="get_dimensions",
        title="Get dimensions",
        annotations=annotations("Get dimensions"),
        description=(
            "List DIMENSION entities (linear, aligned, angular, radius, diameter, ordinate, arc) with the measured "
            "value, any text override, the text shown in the drawing, dimension style and definition points. "
            "Values are in drawing units (see units). Paginated."
        ),
    )
    async def get_dimensions(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        layer: LayerFilter = None,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, GetDimensionsResult]:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            items = await asyncio.to_thread(loaded.memo, "dimensions", lambda: analysis.dimension_items(loaded.doc))
            if layer:
                key = layer.lower()
                items = [i for i in items if i["layer"].lower() == key]
            units = await asyncio.to_thread(loaded.memo, "units", lambda: analysis.drawing_units(loaded.doc))
            page, meta = paginate(items, offset, limit, budget)
            return to_result(GetDimensionsResult(file=file_ref(loaded), units=units, items=page, **meta))

        return await run_tool("get_dimensions", ctx, body, provider=provider, file_id=file_id)
