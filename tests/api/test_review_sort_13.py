"""(fork) 第 13 批: 追踪列表、逐片结论、查询预设结果的服务端排序 (默认顺序不变, 升降序, 空值最后, 非法值 422, 翻页接得上)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.api.result_sort import sort_result_rows
from amane.db.models import FacetKind, SavedQueryEntity, SortOrder
from amane.db.repos import TrackingRow
from amane.forum.plan import ORIGIN_MANUAL

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _col(client: AsyncClient, url: str, key: str, **params: Any) -> list[Any]:
    resp = await client.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return [i[key] for i in resp.json()["items"]]


async def test_forum_tracking_sort(client: AsyncClient, repo: Repository) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    await repo.forum_tracking_save(
        [
            TrackingRow(
                "BBB-002", ORIGIN_MANUAL, None, now, now + timedelta(hours=2), stop_after=now + timedelta(days=3)
            ),
            TrackingRow("AAA-001", "wanted", None, now, now + timedelta(hours=1), last_searched_at=now),
            TrackingRow("CCC-003", ORIGIN_MANUAL, None, now, None, found=True),  # 已找到
            TrackingRow("DDD-004", ORIGIN_MANUAL, None, now, None),  # 已结束
        ]
    )
    default = await _col(client, "forum/tracking", "number")
    assert default == ["AAA-001", "BBB-002", "CCC-003", "DDD-004"]  # 默认: 还在找的在前, 其余按番号
    assert await _col(client, "forum/tracking", "number", sort="number", order="desc") == [
        "DDD-004",
        "CCC-003",
        "BBB-002",
        "AAA-001",
    ]
    # 状态: 还在找 < 已找到 < 已结束; 同键按默认顺序破平
    assert await _col(client, "forum/tracking", "number", sort="status") == ["AAA-001", "BBB-002", "CCC-003", "DDD-004"]
    assert await _col(client, "forum/tracking", "number", sort="status", order="desc") == [
        "DDD-004",
        "CCC-003",
        "AAA-001",
        "BBB-002",
    ]
    # 空值最后 (升降序都是)
    assert (await _col(client, "forum/tracking", "number", sort="last_searched_at"))[0] == "AAA-001"
    assert (await _col(client, "forum/tracking", "number", sort="last_searched_at", order="desc"))[0] == "AAA-001"
    assert (await _col(client, "forum/tracking", "number", sort="stop_after"))[0] == "BBB-002"
    assert await _col(client, "forum/tracking", "origin", sort="origin") == ["manual", "manual", "manual", "wanted"]
    first = await _col(client, "forum/tracking", "number", sort="status", limit=2)
    rest = await _col(client, "forum/tracking", "number", sort="status", offset=2)
    assert first + rest == await _col(client, "forum/tracking", "number", sort="status")
    assert (await client.get("forum/tracking", params={"sort": "bogus"})).status_code == 422
    assert (await client.get("forum/tracking", params={"sort": "number", "order": "up"})).status_code == 422


async def test_film_rules_sort(client: AsyncClient, repo: Repository) -> None:
    metas = [await repo.upsert_metadata(f"SRT-00{i}", publisher="x", release="2020-06-01") for i in range(1, 4)]
    ids = [m.id for m in metas if m.id is not None]
    assert len(ids) == 3
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(ids[0], "C", "Y"), (ids[1], "A", "Z")], task_id=21)
    await repo.upsert_film_rules(FacetKind.STUDIO, [(ids[2], "B", "X")], task_id=5)

    default = await _col(client, "facets/film-rules", "number")
    assert sorted(default) == ["SRT-001", "SRT-002", "SRT-003"]
    assert await _col(client, "facets/film-rules", "source_name", sort="source") == ["A", "B", "C"]
    assert await _col(client, "facets/film-rules", "source_name", sort="source", order="desc") == ["C", "B", "A"]
    assert await _col(client, "facets/film-rules", "target_name", sort="target") == ["X", "Y", "Z"]
    assert await _col(client, "facets/film-rules", "number", sort="number", order="desc") == [
        "SRT-003",
        "SRT-002",
        "SRT-001",
    ]
    assert await _col(client, "facets/film-rules", "task_id", sort="task") == [5, 21, 21]
    assert await _col(client, "facets/film-rules", "kind", sort="kind") == ["publisher", "publisher", "studio"]
    assert len(await _col(client, "facets/film-rules", "id", sort="time")) == 3
    first = await _col(client, "facets/film-rules", "source_name", sort="source", limit=1)
    rest = await _col(client, "facets/film-rules", "source_name", sort="source", offset=1)
    assert first + rest == ["A", "B", "C"]
    assert (await client.get("facets/film-rules", params={"sort": "bogus"})).status_code == 422
    assert (await client.get("facets/film-rules", params={"sort": "source", "order": "up"})).status_code == 422


async def test_sort_result_rows_units() -> None:
    rows = [["b", 2, None], ["a", 10, 1.5], ["c", None, 0.5], ["a", 3, None]]
    cols = ["s", "n", "f"]
    assert [r[0] for r in sort_result_rows(rows, cols, "s", None)] == ["a", "a", "b", "c"]  # 同键保持原序: 10 在 3 前
    assert [r[1] for r in sort_result_rows(rows, cols, "s", None)][:2] == [10, 3]
    assert [r[1] for r in sort_result_rows(rows, cols, "n", SortOrder.ASC)] == [2, 3, 10, None]
    assert [r[1] for r in sort_result_rows(rows, cols, "n", SortOrder.DESC)] == [10, 3, 2, None]  # 空值恒最后
    assert [r[2] for r in sort_result_rows(rows, cols, "f", SortOrder.DESC)] == [1.5, 0.5, None, None]
    with pytest.raises(KeyError):
        sort_result_rows(rows, cols, "zzz", None)
    mixed = [["x"], [5], ["a"], [True]]
    assert sort_result_rows(mixed, ["v"], "v", None) == [[True], [5], ["a"], ["x"]]


async def test_saved_query_result_sort(client: AsyncClient, repo: Repository) -> None:
    session = await repo.create_agent_session(title="sort")
    assert session.id is not None
    for n in ("SQ-003", "SQ-001", "SQ-002"):
        await repo.upsert_metadata(number=n, title=f"t-{n}")
    sq = await repo.create_saved_query(
        name="排序",
        sql="SELECT number AS num, length(number) AS n FROM metadata WHERE number LIKE 'SQ-%' ORDER BY id",
        entity=SavedQueryEntity.DATA,
        session_id=session.id,
    )
    assert sq.id is not None
    url = f"/saved-queries/{sq.id}/result"

    async def nums(**params: Any) -> list[str]:
        resp = await client.get(url, params=params)
        assert resp.status_code == 200, resp.text
        return [r[0] for r in resp.json()["rows"]]

    assert await nums() == ["SQ-003", "SQ-001", "SQ-002"]  # 默认: 查询自己的顺序
    assert await nums(sort="num") == ["SQ-001", "SQ-002", "SQ-003"]
    assert await nums(sort="num", order="desc") == ["SQ-003", "SQ-002", "SQ-001"]
    assert await nums(sort="num", limit=2) + await nums(sort="num", offset=2) == ["SQ-001", "SQ-002", "SQ-003"]
    assert await nums(sort="n") == ["SQ-003", "SQ-001", "SQ-002"]  # 同键保持原序
    assert (await client.get(url, params={"sort": "nope"})).status_code == 422
    assert (await client.get(url, params={"sort": "num", "order": "up"})).status_code == 422
