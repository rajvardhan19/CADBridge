"""list_drawings."""

from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult
from pydantic import Field

from cadbridge.config import Settings
from cadbridge.models import DrawingFile, ListDrawingsResult
from cadbridge.service import DrawingService
from cadbridge.tools._common import DEFAULT_LIMIT, Limit, Offset, annotations, paginate, run_tool, to_result


def register(server: MCPServer, service: DrawingService, settings: Settings, Provider: Any, default: str) -> None:
    @server.tool(
        name="list_drawings",
        title="List drawings",
        annotations=annotations("List drawings"),
        description=(
            "List the AutoCAD drawings (.dwg and .dxf) in the configured drive folder or one of its subfolders. "
            "Returns each file's id (pass it as file_id to the other tools), name, path, size and modified time. "
            "Paginated: if has_more is true, call again with offset=next_offset."
        ),
    )
    async def list_drawings(
        ctx: Context,
        provider: Provider = default,
        folder: Annotated[
            str | None,
            Field(
                max_length=1024,
                description="Subfolder path relative to the configured root, e.g. 'Tower/Level 2'. Omit for the root.",
            ),
        ] = None,
        recursive: Annotated[bool, Field(description="Also list files in subfolders.")] = False,
        name_contains: Annotated[
            str | None, Field(max_length=256, description="Only files whose name contains this text (case-insensitive).")
        ] = None,
        limit: Limit = DEFAULT_LIMIT,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, ListDrawingsResult]:
        async def body() -> CallToolResult:
            result = await service.list_drawings(provider, folder, recursive)
            files = result.files
            if name_contains:
                needle = name_contains.lower()
                files = [f for f in files if needle in f.name.lower()]
            items = [
                DrawingFile(
                    id=f.id,
                    name=f.name,
                    path=f.path,
                    format=f.format,
                    size=f.size,
                    modified_time=f.modified_time.isoformat() if f.modified_time else None,
                ).model_dump(mode="json", exclude_none=True)
                for f in files
            ]
            page, meta = paginate(items, offset, limit, settings.response_max_chars)
            note = None
            if result.truncated:
                meta["truncated"] = True
                note = (
                    f"The folder scan stopped after {settings.list_scan_limit:,} entries (LIST_SCAN_LIMIT), so some "
                    "files may be missing. Narrow the search with folder or name_contains."
                )
            elif not files:
                note = "No .dwg or .dxf files matched."
                if not recursive:
                    note += " Try recursive=true to include subfolders."
            return to_result(
                ListDrawingsResult(
                    provider=service.provider(provider).name,
                    folder=folder or "/",
                    recursive=recursive,
                    items=page,
                    note=note,
                    **meta,
                )
            )

        return await run_tool("list_drawings", ctx, body, provider=provider)
