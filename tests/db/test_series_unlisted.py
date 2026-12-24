"""一览没列出、但片库里归在同一系列的影片: 读取时并进清单显示, 不落库."""

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_facets import WorkFormat, WorkSource
from amane.db.models import SeriesWorkStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _catalog(repo: Repository, *listed: str) -> int:
    """系列「甲」(A-1 在片库里) 关联一张清单, 清单里是 ``listed``."""
    await repo.upsert_metadata("A-1", series="甲")
    [ref] = await repo.list_series_without_catalog()
    catalog = await repo.link_series_catalog(ref.id, "100", "甲")
    assert catalog.id is not None
    await repo.apply_series_works(
        catalog.id, [SeriesWork(number=n, title=f"标题 {n}", release="2026-01-01") for n in listed]
    )
    return catalog.id


async def _rows(repo: Repository, catalog_id: int) -> dict[str, tuple[SeriesWorkStatus, bool]]:
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    return {row.work.number: (row.status, row.unlisted) for row in detail.works}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("number", "series", "expected"),
    [
        pytest.param("A-9", "甲", True, id="same-series"),
        pytest.param("a-1", "甲", False, id="listed-in-another-case"),
        pytest.param("A-9", "乙", False, id="other-series"),
        pytest.param("A-9", None, False, id="no-series"),
    ],
)
async def test_which_films_are_added(repo: Repository, number: str, series: str | None, expected: bool) -> None:
    catalog_id = await _catalog(repo, "A-1", "A-2")
    await repo.upsert_metadata(number, series=series)
    rows = await _rows(repo, catalog_id)
    assert rows.pop("A-9", None) == ((SeriesWorkStatus.METADATA_ONLY, True) if expected else None)
    assert rows == {"A-1": (SeriesWorkStatus.METADATA_ONLY, False), "A-2": (SeriesWorkStatus.MISSING, False)}


@pytest.mark.asyncio(loop_scope="function")
async def test_counted_like_listed_works_and_never_stored(repo: Repository) -> None:
    """详情与总览都算上它, 但不写进清单; 网站补列以后只剩一条, 并回到一览里."""
    catalog_id = await _catalog(repo, "A-1", "A-2")
    film = await repo.upsert_metadata("A-9", series="甲", title="译名", release="2026-03-01", actors=["演员甲"])
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    await repo.create_media_file(library.id, path="/lib/A-9.mp4", metadata_id=film.id)
    await repo.upsert_metadata("A-9", variant="2009", series="甲")  # 同号的兄弟条目不多出一条, 状态仍取最好的

    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert [row.work.number for row in detail.works] == ["A-9", "A-1", "A-2"]  # 按发售日新的在前
    added = detail.works[0]
    assert (added.status, added.sources, added.work.actors) == (SeriesWorkStatus.OWNED, frozenset(), ["演员甲"])
    [summary] = await repo.list_series_catalog_summaries()
    assert summary.total == 3
    assert summary.counts == {
        SeriesWorkStatus.OWNED: 1,
        SeriesWorkStatus.METADATA_ONLY: 1,
        SeriesWorkStatus.MISSING: 1,
    }
    assert {w.number for w in await repo.list_series_catalog_works(catalog_id)} == {"A-1", "A-2"}

    await repo.apply_series_works(catalog_id, [SeriesWork(number=n, title=f"标题 {n}") for n in ("A-1", "A-2", "A-9")])
    assert await _rows(repo, catalog_id) == {
        "A-9": (SeriesWorkStatus.OWNED, False),
        "A-1": (SeriesWorkStatus.METADATA_ONLY, False),
        "A-2": (SeriesWorkStatus.MISSING, False),
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_not_filtered_by_source_but_by_format(repo: Repository) -> None:
    """不属于任何来源网站: 只看 MGStage 时照样算, 也不多出一个来源; 画面形态按日文原题认, VR 的仍归 VR."""
    catalog_id = await _catalog(repo, "A-1", "A-2")
    await repo.apply_series_works(catalog_id, [SeriesWork(number="M-1", title="M")], site=WorkSource.MGSTAGE)
    await repo.upsert_metadata("A-8", series="甲", title="平面")
    await repo.upsert_metadata("A-9", series="甲", title="译名没有标记", raw={"dmm": {"title": "【VR】作品"}})
    await repo.set_series_catalog_sources(catalog_id, [WorkSource.MGSTAGE])

    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert detail.view.sources.counts == {WorkSource.DMM: 2, WorkSource.MGSTAGE: 1}
    assert detail.view.formats.counts == {WorkFormat.FLAT: 4, WorkFormat.VR: 1}
    assert {row.work.number: row.format for row in detail.works if row.unlisted} == {
        "A-8": WorkFormat.FLAT,
        "A-9": WorkFormat.VR,
    }
    [summary] = await repo.list_series_catalog_summaries()
    assert summary.total == 2  # M-1 与 A-8


@pytest.mark.asyncio(loop_scope="function")
async def test_catalog_without_local_series_gets_nothing(repo: Repository) -> None:
    """没有本地系列关联的清单无从按系列补, 原样显示."""
    catalog_id = await _catalog(repo, "B-1")
    assert await _rows(repo, catalog_id) == {
        "A-1": (SeriesWorkStatus.METADATA_ONLY, True),
        "B-1": (SeriesWorkStatus.MISSING, False),
    }
    [ref] = (await repo.list_series_catalog_summaries())[0].series
    other = await repo.link_series_catalog(ref.id, "200", "甲")
    assert other.id is not None and other.id != catalog_id
    assert await _rows(repo, catalog_id) == {"B-1": (SeriesWorkStatus.MISSING, False)}
    assert await _rows(repo, other.id) == {"A-1": (SeriesWorkStatus.METADATA_ONLY, True)}
