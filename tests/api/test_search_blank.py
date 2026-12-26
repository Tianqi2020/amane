"""(fork) 列表接口的搜索词去掉首尾空白, 只有空白等于没给."""

import pytest
from httpx import AsyncClient

from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord


async def _seed(repo: Repository) -> None:
    library = await repo.create_library(name="blank", path="/blank")
    assert library.id is not None
    await repo.upsert_metadata(number="ABC-005", title="标题甲", studio="制作商甲")
    await repo.upsert_metadata(number="XYZ-001", title="标题乙", studio="制作商乙")
    await repo.create_media_file(library.id, path="/blank/ABC-005.mp4")
    async with repo._write_session() as session:
        session.add(UndoRecord(kind="k", title="记录甲", action="a"))
        await session.commit()


async def _totals(client: AsyncClient, term: str) -> list[int]:
    paths = (("metadata", "search"), ("facets/studio", "search"), ("media", "search"), ("undo", "q"))
    totals = []
    for path, name in paths:
        response = await client.get(path, params={name: term} if term else {})
        assert response.status_code == 200, response.text
        totals.append(response.json()["total"])
    return totals


@pytest.mark.asyncio
async def test_blank_search_is_no_search(client: AsyncClient, repo: Repository) -> None:
    await _seed(repo)
    assert await _totals(client, "   ") == await _totals(client, "") == [2, 2, 1, 1]


@pytest.mark.asyncio
async def test_surrounding_blanks_are_ignored(client: AsyncClient, repo: Repository) -> None:
    await _seed(repo)
    assert (await _totals(client, "  ABC-005 "))[0] == 1
    assert (await _totals(client, " 制作商甲  "))[1] == 1
    assert (await _totals(client, " ABC-005  "))[2] == 1
    assert (await _totals(client, " 记录甲 "))[3] == 1
