"""(fork) 分类列表的海报模式 (``with_cover``) 与「全部」用的单页上限."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.api.support.facet_covers import FACET_LIST_MAX

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_with_cover_lists_one_cover_per_facet_with_posters(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(
        number="CCC-001", series="系列甲", release="2020-01-01", poster_urls=["https://img.example/1.jpg"]
    )
    newer = await repo.upsert_metadata(
        number="CCC-002", series="系列甲", release="2022-01-01", poster_urls=["https://img.example/2.jpg"]
    )
    await repo.upsert_metadata(number="CCC-003", series="系列乙")

    plain = (await client.get("facets/series")).json()
    covered = (await client.get("facets/series", params={"with_cover": "true"})).json()

    assert plain["covers"] is None
    ids = {item["name"]: item["id"] for item in covered["items"]}
    assert covered["covers"] == [
        {
            "facet_id": ids["系列甲"],
            "metadata_id": newer.id,
            "number": "CCC-002",
            "poster_url": "https://img.example/2.jpg",
            "mosaic_urls": [],
        }
    ]
    assert [(item["series_owned"], item["series_total"]) for item in covered["items"]] == [
        (None, None)
    ] * 2  # 没有补全数据


@pytest.mark.parametrize(
    ("limit", "status"),
    [(1, 200), (1001, 200), (FACET_LIST_MAX, 200), (FACET_LIST_MAX + 1, 422), (0, 422)],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_page_limit_allows_all(client: AsyncClient, limit: int, status: int) -> None:
    resp = await client.get("facets/tag", params={"limit": limit})
    assert resp.status_code == status
