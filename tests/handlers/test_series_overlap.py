"""两个系列是不是同一个: 作品清单大半相同的进待审; 不同片商的同名系列、DMM 自己分开登记的系列不问人."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import select

from amane.config import HotSettings
from amane.crawlers.models import SeriesWork
from amane.db.models import FacetDedupStatus, FacetKind, Metadata, Series
from amane.handlers.facet_dedup import FacetDedupHandler
from amane.handlers.models import FacetDedupPayload
from amane.handlers.series_overlap import overlapping_series

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _numbers(start: int, stop: int) -> list[str]:
    return [f"ABC-{i:03d}" for i in range(start, stop)]


@pytest.mark.parametrize(
    ("works", "expected"),
    [
        pytest.param({"甲": _numbers(0, 10), "乙": _numbers(2, 12)}, [("乙", "甲", 8)], id="most-of-both"),
        pytest.param({"甲": _numbers(0, 10), "乙": _numbers(0, 30)}, [("乙", "甲", 10)], id="inside-the-longer"),
        pytest.param({"甲": _numbers(0, 10), "乙": _numbers(5, 15)}, [("乙", "甲", 5)], id="exactly-half"),
        pytest.param({"甲": _numbers(0, 12), "乙": _numbers(7, 19)}, [], id="less-than-half"),
        pytest.param({"甲": _numbers(0, 4), "乙": _numbers(0, 4)}, [], id="too-few"),
        pytest.param({"甲": [*_numbers(0, 4), *_numbers(0, 4)], "乙": _numbers(0, 4)}, [], id="repeats-count-once"),
        pytest.param({"甲": _numbers(0, 9)}, [], id="single"),
        pytest.param({"甲": [], "乙": []}, [], id="empty-lists"),
        pytest.param({}, [], id="nothing"),
    ],
)
def test_overlapping_series(works: dict[str, list[str]], expected: list[tuple[str, str, int]]) -> None:
    assert [(*found.names, found.shared) for found in overlapping_series(works)] == expected


async def _store(repo: Repository, films: list[tuple[str, str, dict[str, Any]]]) -> None:
    """(系列, 片商, 快照)."""
    async with repo._write_session() as session:
        for name in dict.fromkeys(series for series, _, _ in films):
            session.add(Series(name=name))
        for index, (series, studio, raw) in enumerate(films):
            session.add(Metadata(number=f"F-{index}", series=series, studio=studio, raw=raw))
        await session.commit()


async def _dedup(repo: Repository) -> list[tuple[set[str], str]]:
    """跑一遍不调模型的系列查重, 返回待审组."""
    await FacetDedupHandler(repo, HotSettings()).handle(
        FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True)
    )
    rows, _ = await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING])
    return [(set(row.names), row.reason) for row in rows]


@pytest.mark.asyncio
async def test_series_sharing_most_works_goes_to_review_once(repo: Repository) -> None:
    await _store(repo, [("春の企画", "S", {}), ("夏の特集", "S", {}), ("秋の記録", "S", {})])
    lists = {"春の企画": _numbers(0, 10), "夏の特集": _numbers(2, 12), "秋の記録": _numbers(40, 50)}
    async with repo._session() as session:
        ids = {row.name: row.id for row in (await session.exec(select(Series))).all()}
    for index, (name, numbers) in enumerate(lists.items()):
        series_id = ids[name]
        assert series_id is not None
        catalog = await repo.link_series_catalog(series_id, str(index), name)
        assert catalog.id is not None
        await repo.apply_series_works(catalog.id, [SeriesWork(number=number) for number in numbers])

    for _ in range(2):
        [(names, reason)] = await _dedup(repo)
        assert names == {"春の企画", "夏の特集"}
        assert "10 部" in reason and "8 部相同" in reason


def _snapshot(name: str, series_id: str) -> dict[str, Any]:
    return {"dmm": {"series": name, "series_id": series_id}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_studio", "second_id", "asked"),
    [
        pytest.param("B社", "2", False, id="two-makers"),
        pytest.param("A社", "2", True, id="same-maker"),
        pytest.param("B社", "1", False, id="same-id-is-merged-elsewhere"),
    ],
)
async def test_variant_names_of_two_makers_are_not_asked(
    repo: Repository, second_studio: str, second_id: str, asked: bool
) -> None:
    first, second = "竜宮の記録", "龍宮の記録"
    await _store(
        repo,
        [(first, "A社", _snapshot(first, "1")), (second, second_studio, _snapshot(second, second_id))],
    )
    assert any(names == {first, second} for names, _ in await _dedup(repo)) is asked


@pytest.mark.parametrize(
    ("dmm_names", "expected"),
    [
        pytest.param({"1": {"学園●の記録"}, "2": {"学園祭の記録 特別編"}}, True, id="two-listed-names"),
        pytest.param({"1": {"○○の記録"}, "2": {"学園の記録"}}, False, id="mask-covers-the-other"),
        pytest.param({"1": {"学園の記録"}, "2": {"学園の記録"}}, False, id="same-name"),
        pytest.param({"1": {"学園の記録"}}, False, id="unknown-name"),
        pytest.param({}, False, id="no-names"),
    ],
)
def test_dmm_names_apart(dmm_names: dict[str, set[str]], expected: bool) -> None:
    from amane.handlers.facet_dedup import _Run

    run = _Run(FacetKind.SERIES)
    run.series_ids = {"甲": {"1"}, "乙": {"2"}}
    run.dmm_names = dmm_names
    assert FacetDedupHandler._dmm_names_apart(run, ["甲", "乙"]) is expected
