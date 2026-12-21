"""(fork) 片库「系列」页签: 列哪些系列、每行的统计、排序与分页."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind, SortOrder
from amane.db.repos import SeriesShelfSort

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _series_id(repo: Repository, name: str) -> int:
    items, _total = await repo.list_facets(FacetKind.SERIES, search=name, limit=50)
    return next(item.id for item in items if item.name == name)


async def _favorite(repo: Repository, name: str) -> None:
    await repo.set_facets_favorite(FacetKind.SERIES, [await _series_id(repo, name)], True)


@pytest.mark.asyncio(loop_scope="function")
async def test_row_stats(repo: Repository) -> None:
    await repo.upsert_metadata(number="SHF-001", series="系列甲", release="2020-03-01")
    await repo.upsert_metadata(number="SHF-002", series="系列甲", release="2022-07-09")
    await repo.upsert_metadata(number="SHF-003", series="系列甲", release="")
    await repo.upsert_metadata(number="SHF-004", series="系列甲", release=None)
    newest = await repo.upsert_metadata(number="SHF-005", series="系列甲", release="2022-07-09")
    await repo.upsert_metadata(number="SHF-006", series="系列乙", release="2030-01-01")

    rows, total = await repo.series_shelf(sort_by=SeriesShelfSort.NAME, order=SortOrder.ASC)

    assert total == 2
    row = next(r for r in rows if r.name == "系列甲")
    # 空串与 NULL 发行日不进最早 / 最晚, 也不会是最新一部; 同一天取 id 大的; 别的系列的新片不串进来
    assert (row.count, row.release_first, row.release_last) == (5, "2020-03-01", "2022-07-09")
    assert (row.latest_id, row.latest_number) == (newest.id, "SHF-005")
    assert row.is_favorite is False


@pytest.mark.parametrize(
    ("studios", "expected"),
    [
        pytest.param(["Studio B", "Studio B", "Studio A"], "Studio B", id="most-films"),
        pytest.param(["Studio B", "Studio A"], "Studio A", id="tie-by-name"),
        pytest.param(["", None, "Studio C"], "Studio C", id="blank-not-a-studio"),
        pytest.param([None, ""], None, id="none"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_row_studio(repo: Repository, studios: list[str | None], expected: str | None) -> None:
    for i, studio in enumerate(studios):
        await repo.upsert_metadata(number=f"STU-00{i}", series="系列甲", studio=studio)

    (row,), _total = await repo.series_shelf()

    assert row.studio == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_series_without_release_or_studio(repo: Repository) -> None:
    only = await repo.upsert_metadata(number="SHF-101", series="系列乙")

    (row,), _total = await repo.series_shelf()

    assert (row.release_first, row.release_last, row.studio) == (None, None, None)
    assert row.latest_id == only.id


@pytest.mark.parametrize(
    ("favorite", "expected"),
    [
        # 片库全部: 只列有影片的系列, 收藏与否都列
        pytest.param(False, {"系列甲": 1, "系列乙": 1, "系列丁": 1}, id="all-with-films"),
        # 只看收藏: 收藏的系列片库里没有影片也列出, 影片数为 0
        pytest.param(True, {"系列甲": 1, "系列丙": 0}, id="favorites-incl-empty"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_which_series_are_listed(repo: Repository, favorite: bool, expected: dict[str, int]) -> None:
    await repo.upsert_metadata(number="SHF-201", series="系列甲")
    await repo.upsert_metadata(number="SHF-202", series="系列乙")
    await repo.upsert_metadata(number="SHF-203", series="系列丙")
    await _favorite(repo, "系列甲")
    await _favorite(repo, "系列丙")
    await repo.upsert_metadata(number="SHF-203", series="系列丁")  # 系列丙失去唯一一部, 系列实体保留

    rows, total = await repo.series_shelf(favorite=favorite)

    assert {row.name: row.count for row in rows} == expected
    assert total == len(rows)


@pytest.mark.parametrize(
    ("sort_by", "order", "expected"),
    [
        pytest.param(SeriesShelfSort.LATEST, SortOrder.DESC, ["B新", "A旧", "C无日期"], id="latest-desc-missing-last"),
        pytest.param(SeriesShelfSort.LATEST, SortOrder.ASC, ["A旧", "B新", "C无日期"], id="latest-asc-missing-last"),
        pytest.param(SeriesShelfSort.NAME, SortOrder.ASC, ["A旧", "B新", "C无日期"], id="name-asc"),
        pytest.param(SeriesShelfSort.NAME, SortOrder.DESC, ["C无日期", "B新", "A旧"], id="name-desc"),
        pytest.param(SeriesShelfSort.COUNT, SortOrder.DESC, ["C无日期", "A旧", "B新"], id="count-desc"),
        pytest.param(SeriesShelfSort.COUNT, SortOrder.ASC, ["B新", "A旧", "C无日期"], id="count-asc"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_sort(repo: Repository, sort_by: SeriesShelfSort, order: SortOrder, expected: list[str]) -> None:
    await repo.upsert_metadata(number="SRT-001", series="A旧", release="2019-01-01")
    await repo.upsert_metadata(number="SRT-002", series="A旧", release="2018-01-01")
    await repo.upsert_metadata(number="SRT-003", series="B新", release="2024-01-01")
    for i in range(3):
        await repo.upsert_metadata(number=f"SRT-01{i}", series="C无日期", release=None if i else "")

    rows, _total = await repo.series_shelf(sort_by=sort_by, order=order)

    assert [row.name for row in rows] == expected


@pytest.mark.parametrize(
    ("search", "offset", "limit", "expected_names", "expected_total"),
    [
        pytest.param("旅", 0, 20, ["旅の記録", "旅日記"], 2, id="search"),
        pytest.param("没有这个", 0, 20, [], 0, id="no-match"),
        pytest.param(None, 1, 1, ["旅日記"], 3, id="page"),
        pytest.param(None, 5, 10, [], 3, id="past-end"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_search_and_paging(
    repo: Repository,
    search: str | None,
    offset: int,
    limit: int,
    expected_names: list[str],
    expected_total: int,
) -> None:
    for number, series in (("PG-001", "旅の記録"), ("PG-002", "旅日記"), ("PG-003", "温泉")):
        await repo.upsert_metadata(number=number, series=series)

    rows, total = await repo.series_shelf(
        search=search,
        sort_by=SeriesShelfSort.NAME,
        order=SortOrder.ASC,
        offset=offset,
        limit=limit,
    )

    assert [row.name for row in rows] == expected_names
    assert total == expected_total
