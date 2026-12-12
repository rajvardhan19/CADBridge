"""Render a drawing layout to PNG with ezdxf's drawing add-on and matplotlib (Agg)."""

from __future__ import annotations

import io
import threading
from dataclasses import dataclass

import matplotlib

matplotlib.use("Agg")

from ezdxf.addons.drawing import Frontend, RenderContext  # noqa: E402
from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration, TextPolicy  # noqa: E402
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend  # noqa: E402
from ezdxf.document import Drawing  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

from cadbridge.cad.analysis import get_layout  # noqa: E402
from cadbridge.errors import RenderError  # noqa: E402

MAX_PIXELS = 2000
MIN_PIXELS = 200
_DPI = 100
# matplotlib keeps global state (font caches, etc.); serialize renders.
_render_lock = threading.Lock()


@dataclass
class RenderResult:
    png: bytes
    width: int
    height: int
    layout: str
    entity_count: int
    layers: list[str] | None
    missing_layers: list[str]
    text_omitted: bool = False


def render_png(
    doc: Drawing,
    *,
    layers: list[str] | None = None,
    layout: str | None = None,
    max_size: int = 1200,
    max_entities: int = 250_000,
) -> RenderResult:
    max_size = max(MIN_PIXELS, min(int(max_size), MAX_PIXELS))
    space = get_layout(doc, layout)
    entity_count = len(space)
    if entity_count > max_entities:
        raise RenderError(
            f"This layout has {entity_count:,} entities, more than the preview limit of {max_entities:,} "
            "(RENDER_MAX_ENTITIES). Try rendering only some layers."
            if not layers
            else f"This layout has {entity_count:,} entities, more than the preview limit of {max_entities:,}."
        )

    known = {layer.dxf.name.lower(): layer.dxf.name for layer in doc.layers}
    wanted: set[str] | None = None
    missing: list[str] = []
    selected: list[str] | None = None
    if layers:
        wanted = set()
        selected = []
        for name in layers:
            key = name.strip().lower()
            if key in known:
                wanted.add(key)
                selected.append(known[key])
            else:
                missing.append(name)
        if not wanted:
            raise RenderError(
                "None of the requested layers exist in this drawing. Use list_layers to see the layer names."
            )

    text_omitted = False
    with _render_lock:
        try:
            buffer = _draw(doc, space, wanted, max_size, TextPolicy.FILLING)
        except Exception as exc:
            if "font" not in type(exc).__name__.lower():
                raise RenderError(
                    f"The drawing could not be rendered ({type(exc).__name__}). The other tools can still read it."
                ) from None
            # No usable font on this server: render the geometry without text rather than fail.
            text_omitted = True
            try:
                buffer = _draw(doc, space, wanted, max_size, TextPolicy.IGNORE)
            except Exception as exc2:
                raise RenderError(
                    f"The drawing could not be rendered ({type(exc2).__name__}). The other tools can still read it."
                ) from None

    png = buffer.getvalue()
    real_w, real_h = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    return RenderResult(
        png=png,
        width=real_w,
        height=real_h,
        layout=space.name,
        entity_count=entity_count,
        layers=selected,
        missing_layers=missing,
        text_omitted=text_omitted,
    )


def _draw(doc: Drawing, space, wanted: set[str] | None, max_size: int, text_policy: TextPolicy) -> io.BytesIO:
    ctx = RenderContext(doc)
    if wanted is not None:

        def only_wanted(layer_props) -> None:  # noqa: ANN001 - list of ezdxf LayerProperties
            for props in layer_props:
                props.is_visible = props.layer.lower() in wanted

        ctx.set_layer_properties_override(only_wanted)
    fig = Figure()
    FigureCanvasAgg(fig)
    ax = fig.add_axes((0, 0, 1, 1))
    ax.set_axis_off()
    backend = MatplotlibBackend(ax)
    config = Configuration(background_policy=BackgroundPolicy.WHITE, text_policy=text_policy)
    Frontend(ctx, backend, config=config).draw_layout(space, finalize=True)

    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    width_units, height_units = abs(x1 - x0) or 1.0, abs(y1 - y0) or 1.0
    if width_units >= height_units:
        width_px = max_size
        height_px = max(MIN_PIXELS // 4, round(max_size * height_units / width_units))
    else:
        height_px = max_size
        width_px = max(MIN_PIXELS // 4, round(max_size * width_units / height_units))
    width_px, height_px = min(width_px, MAX_PIXELS), min(height_px, MAX_PIXELS)
    fig.set_size_inches(width_px / _DPI, height_px / _DPI)
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=_DPI, facecolor="white")
    return buffer
