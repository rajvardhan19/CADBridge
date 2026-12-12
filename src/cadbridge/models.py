"""Response models. They define each tool's output schema."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Page(BaseModel):
    total: int = Field(description="Total number of matching items.")
    offset: int
    limit: int
    returned: int
    has_more: bool = Field(description="True if more items exist; call again with offset=next_offset.")
    next_offset: int | None = None
    truncated: bool = Field(
        default=False, description="True if this page was shortened to keep the response compact."
    )


class FileRef(BaseModel):
    provider: str
    id: str
    name: str
    path: str
    version: str | None = None
    modified_time: str | None = None


class DrawingFile(BaseModel):
    id: str = Field(description="Pass this to the other tools as file_id.")
    name: str
    path: str
    format: Literal["dwg", "dxf"]
    size: int | None = None
    modified_time: str | None = None


class ListDrawingsResult(Page):
    provider: str
    folder: str
    recursive: bool
    items: list[DrawingFile]
    note: str | None = None


class Units(BaseModel):
    code: int = Field(description="DXF $INSUNITS code.")
    name: str
    measurement: Literal["metric", "imperial"] | None = None


class Extents(BaseModel):
    min: list[float | None]
    max: list[float | None]
    width: float | None = None
    height: float | None = None
    source: Literal["computed", "header"]


class LayoutCount(BaseModel):
    name: str
    entity_count: int


class Recovery(BaseModel):
    errors: int
    fixes: int


class DrawingSummary(BaseModel):
    file: FileRef
    source_format: Literal["dwg", "dxf"]
    size: int | None = None
    modified_time: str | None = None
    dxf_version: str
    release: str | None = None
    units: Units
    extents: Extents | None = None
    layer_count: int
    block_count: int = Field(description="Named (non-anonymous) block definitions.")
    anonymous_block_count: int
    modelspace_entity_count: int
    entity_counts: dict[str, int] = Field(description="Model-space entities by type.")
    paperspace_layouts: list[LayoutCount]
    recovery: Recovery | None = Field(
        default=None, description="Present when the file had structural problems that were repaired on load."
    )


class LayerInfo(BaseModel):
    name: str
    color: int = Field(description="AutoCAD Color Index (1-255).")
    true_color: str | None = None
    linetype: str
    on: bool
    frozen: bool
    locked: bool
    plot: bool
    entity_count: int = Field(description="Entities on this layer across model space and all layouts.")
    defined: bool = Field(description="False if entities use the layer but it is missing from the layer table.")


class ListLayersResult(Page):
    file: FileRef
    items: list[LayerInfo]


class TextItem(BaseModel):
    handle: str
    type: str
    text: str
    layer: str
    layout: str | None = None
    block: str | None = Field(default=None, description="Owning block (for attributes and block-definition text).")
    tag: str | None = None
    position: list[float | None] | None = None
    height: float | None = None
    truncated: bool | None = None


class TextFilters(BaseModel):
    layer: str | None = None
    contains: str | None = None
    include_block_definitions: bool = False


class ExtractTextResult(Page):
    file: FileRef
    filters: TextFilters
    items: list[TextItem]


class InsertSample(BaseModel):
    layout: str
    handle: str
    position: list[float | None]
    attributes: dict[str, str]


class BlockInfo(BaseModel):
    name: str
    insert_count: int = Field(description="Inserts placed directly in model space or layouts.")
    insert_count_by_layout: dict[str, int]
    nested_insert_count: int = Field(description="Inserts inside other block definitions.")
    entity_count: int
    attribute_tags: list[str]
    likely_title_block: bool
    anonymous: bool = False
    dynamic_instance_count: int | None = None
    xref_path: str | None = None
    insert_samples: list[InsertSample] | None = Field(
        default=None, description="Attribute values of the first few inserts (title blocks, tags)."
    )
    insert_samples_truncated: bool | None = None


class ListBlocksResult(Page):
    file: FileRef
    items: list[BlockInfo]


class EntityItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    handle: str
    type: str
    layer: str


class EntityFilters(BaseModel):
    layout: str
    layer: str | None = None
    entity_type: str | None = None


class GetEntitiesResult(Page):
    file: FileRef
    filters: EntityFilters
    items: list[EntityItem]


class DimensionItem(BaseModel):
    handle: str
    dimtype: str
    measurement: float | None = Field(default=None, description="Measured value (drawing units; degrees for angular).")
    text_override: str | None = Field(default=None, description="User text replacing or wrapping ('<>') the value.")
    displayed_text: str | None = None
    displayed_text_source: Literal["drawing", "computed"] | None = None
    layer: str
    layout: str
    dimstyle: str
    points: dict[str, Any] = Field(default_factory=dict)


class GetDimensionsResult(Page):
    file: FileRef
    units: Units
    items: list[DimensionItem]


class PreviewInfo(BaseModel):
    file: FileRef
    layout: str
    width: int
    height: int
    entity_count: int
    layers: list[str] | None = None
    missing_layers: list[str] | None = None
    text_omitted: bool | None = Field(default=None, description="True if text could not be drawn (no fonts).")
