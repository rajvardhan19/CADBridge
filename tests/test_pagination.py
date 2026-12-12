from __future__ import annotations

import pytest
from mcp import Client

from cadbridge.server import build_mcp, build_service
from cadbridge.tools._common import MAX_LIMIT, paginate
from tests.conftest import call, make_settings

pytestmark = pytest.mark.anyio

GRID = "Grid-Many.dxf"  # 450 LINEs on GRID + 1 TEXT


def test_paginate_basics() -> None:
    items = [{"i": i} for i in range(10)]
    page, meta = paginate(items, 0, 4, 10_000)
    assert [p["i"] for p in page] == [0, 1, 2, 3]
    assert meta == {"total": 10, "offset": 0, "limit": 4, "returned": 4, "has_more": True, "next_offset": 4,
                    "truncated": False}
    page, meta = paginate(items, 8, 4, 10_000)
    assert [p["i"] for p in page] == [8, 9] and meta["has_more"] is False and meta["next_offset"] is None
    page, meta = paginate(items, 50, 4, 10_000)
    assert page == [] and meta["total"] == 10 and meta["has_more"] is False


def test_paginate_clamps_limit() -> None:
    items = [{"i": i} for i in range(1500)]
    page, meta = paginate(items, 0, 5000, 10**9)
    assert meta["limit"] == MAX_LIMIT == 1000 and len(page) == 1000 and meta["next_offset"] == 1000


def test_paginate_budget_truncates_but_keeps_paging_consistent() -> None:
    items = [{"text": "x" * 100} for _ in range(50)]
    page, meta = paginate(items, 0, 50, 1000)
    assert 0 < len(page) < 50
    assert meta["truncated"] is True and meta["has_more"] is True
    assert meta["next_offset"] == len(page)
    page, meta = paginate(items, 0, 5, 1)  # always returns at least one item
    assert len(page) == 1


async def test_entities_default_page_and_walk(client) -> None:
    _, data = await call(client, "get_entities", {"file_id": GRID})
    assert data["limit"] == 200 and data["returned"] == 200 and data["total"] == 451
    assert data["has_more"] is True and data["next_offset"] == 200

    handles: list[str] = []
    offset = 0
    while True:
        _, data = await call(client, "get_entities", {"file_id": GRID, "limit": 150, "offset": offset})
        handles += [i["handle"] for i in data["items"]]
        if not data["has_more"]:
            break
        offset = data["next_offset"]
    assert len(handles) == len(set(handles)) == 451


async def test_entities_limit_capped_at_1000(client) -> None:
    _, data = await call(client, "get_entities", {"file_id": GRID, "limit": 5000})
    assert data["limit"] == 1000 and data["returned"] == 451 and data["has_more"] is False


async def test_entities_filtered_total(client) -> None:
    _, data = await call(client, "get_entities", {"file_id": GRID, "layer": "GRID", "limit": 10, "offset": 445})
    assert data["total"] == 450 and data["returned"] == 5 and data["has_more"] is False


async def test_invalid_paging_values_rejected(client) -> None:
    result, _ = await call(client, "get_entities", {"file_id": GRID, "limit": 0})
    assert result.is_error
    result, _ = await call(client, "get_entities", {"file_id": GRID, "offset": -1})
    assert result.is_error


async def test_response_budget_truncation(tmp_path, sample_root) -> None:
    settings = make_settings(tmp_path, sample_root, response_max_chars=5000)
    async with Client(build_mcp(settings, build_service(settings))) as client:
        _, data = await call(client, "get_entities", {"file_id": GRID, "limit": 1000})
        assert data["truncated"] is True and data["has_more"] is True
        assert data["returned"] < 1000 and data["next_offset"] == data["returned"]


async def test_every_list_tool_reports_paging_fields(client) -> None:
    calls = [
        ("list_drawings", {}),
        ("list_layers", {"file_id": GRID}),
        ("extract_text", {"file_id": GRID}),
        ("list_blocks", {"file_id": GRID}),
        ("get_entities", {"file_id": GRID}),
        ("get_dimensions", {"file_id": GRID}),
    ]
    for name, args in calls:
        _, data = await call(client, name, args)
        for key in ("total", "offset", "limit", "returned", "has_more", "truncated"):
            assert key in data, (name, key)
