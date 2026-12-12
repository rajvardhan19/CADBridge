"""render_preview."""

import asyncio
import base64
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import Field

from cadbridge.cad.render import MAX_PIXELS, render_png
from cadbridge.config import Settings
from cadbridge.models import PreviewInfo
from cadbridge.service import DrawingService
from cadbridge.tools._common import FileId, LayoutParam, annotations, compact_json, file_ref, run_tool


def register(server: MCPServer, service: DrawingService, settings: Settings, Provider: Any, default: str) -> None:
    @server.tool(
        name="render_preview",
        title="Render preview",
        annotations=annotations("Render preview"),
        structured_output=False,
        description=(
            "Render model space (or a layout) of a drawing to a PNG image, optionally showing only some layers. "
            f"The longest side is at most {MAX_PIXELS} px. Useful to see the drawing; use the other tools for "
            "exact values."
        ),
    )
    async def render_preview(
        ctx: Context,
        file_id: FileId,
        provider: Provider = default,
        layers: Annotated[
            list[Annotated[str, Field(max_length=256)]] | None,
            Field(max_length=200, description="Only render these layers (names from list_layers). Omit for all."),
        ] = None,
        layout: LayoutParam = None,
        max_size: Annotated[
            int, Field(ge=1, description=f"Longest image side in pixels, 200-{MAX_PIXELS} (default 1200).")
        ] = 1200,
    ) -> CallToolResult:
        async def body() -> CallToolResult:
            loaded = await service.load(provider, file_id)
            key = ("render", tuple(sorted(x.lower() for x in layers)) if layers else None, (layout or "").lower(), max_size)
            result = await asyncio.to_thread(
                loaded.memo,
                key,
                lambda: render_png(
                    loaded.doc,
                    layers=layers,
                    layout=layout,
                    max_size=max_size,
                    max_entities=settings.render_max_entities,
                ),
            )
            info = PreviewInfo(
                file=file_ref(loaded),
                layout=result.layout,
                width=result.width,
                height=result.height,
                entity_count=result.entity_count,
                layers=result.layers,
                missing_layers=result.missing_layers or None,
                text_omitted=result.text_omitted or None,
            )
            return CallToolResult(
                content=[
                    ImageContent(type="image", data=base64.b64encode(result.png).decode("ascii"), mime_type="image/png"),
                    TextContent(type="text", text=compact_json(info.model_dump(mode="json", exclude_none=True))),
                ]
            )

        return await run_tool("render_preview", ctx, body, provider=provider, file_id=file_id)
