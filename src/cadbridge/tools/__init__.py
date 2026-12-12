"""MCP tool registration. Every tool is read-only and annotated as such."""

from mcp.server.mcpserver import MCPServer

from cadbridge.config import Settings
from cadbridge.service import DrawingService
from cadbridge.tools import drawing_tools, drawings, preview
from cadbridge.tools._common import provider_param

TOOL_NAMES = (
    "list_drawings",
    "get_drawing_summary",
    "list_layers",
    "extract_text",
    "list_blocks",
    "get_entities",
    "get_dimensions",
    "render_preview",
)


def register_tools(server: MCPServer, service: DrawingService, settings: Settings) -> None:
    enabled = list(service.providers)
    default = service.default_provider or enabled[0]
    provider_type = provider_param(enabled, default)
    drawings.register(server, service, settings, provider_type, default)
    drawing_tools.register(server, service, settings, provider_type, default)
    preview.register(server, service, settings, provider_type, default)
