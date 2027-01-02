"""(fork) 系列部数「N/X」的总数与系列封面的最新 4 部."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config.manager import SeriesShelfConfig
from amane.crawlers.models import SeriesWork
from amane.db.cloud115_models import Cloud115File
from amane.db.discard import DiscardRecord
from amane.db.models import FacetKind, SeriesWorkKind, SortOrder
from amane.db.repos import SeriesProgress, SeriesShelfSort

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _series_id(repo: Repository, name: str) -> int:
    items, _ = await repo.list_facets(FacetKind.SERIES, search=name, limit=50)
    return next(item.id for item in items if item.name == name)


async def _link(repo: Repository, name: str, dmm_id: str) -> int:
    catalog = await repo.link_series_catalog(await _series_id(repo, name), dmm_id, name)
    assert catalog.id is not None
    return catalog.id


def test_mosaic_cover_is_on_by_default() -> None:
    assert SeriesShelfConfig().mosaic_cover is True


@pytest.mark.asyncio(loop_scope="function")
async def test_totals_match_the_completion_page(repo: Repository) -> None:
    for number, series in (("A-1", "甲"), ("B-1", "乙"), ("C-1", "丙"), ("D-1", "丁")):
        await repo.upsert_metadata(number, series=series)
    shared = await _link(repo, "甲", "100")
    assert await _link(repo, "乙", "100") == shared  # 两个本地系列挂同一张清单
    await _link(repo, "丙", "200")  # 关联了但还没刷新过
    works = [SeriesWork(number=n, title=f"标题 {n}", release="2026-01-01") for n in ("A-1", "A-2", "A-3")]
    # 限定版不计入总数
    await repo.apply_series_works(shared, [*works, SeriesWork(number="TKA-2", title="限定版", release="2026-01-01")])
    ids = [await _series_id(repo, name) for name in ("甲", "乙", "丙", "丁")]

    totals = {i: p.total for i, p in (await repo.series_catalog_progress(ids)).items()}

    [summary] = [s for s in await repo.list_series_catalog_summaries() if s.catalog.id == shared]
    assert summary.total >= 3
    assert totals == {ids[0]: summary.total, ids[1]: summary.total}
    assert await repo.series_catalog_progress([]) == {}


async def _add_video(repo: Repository, number: str) -> None:
    film = await repo.upsert_metadata(number, series="甲")
    assert film.id is not None
    await repo.create_media_file(1, path=f"/lib/{number}.mp4", number=number, metadata_id=film.id)


async def _add_cloud_file(repo: Repository, number: str) -> None:
    async with repo._write_session() as session:
        session.add(
            Cloud115File(
                id=number,
                parent_id="0",
                path=f"/{number}.mp4",
                name=f"{number}.mp4",
                is_dir=False,
                category="video",
                match_key=number.casefold().replace("-", ""),
            )
        )
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_owned_counts_films_of_the_total_not_editions(repo: Repository) -> None:
    """N 与 X 数同一批正片: 正片和它的限定版合算 1; 只有资料不算, 有资料且 115 上有才算, 弃置的照算."""
    await repo.upsert_metadata("ABC-001", series="甲")
    catalog_id = await _link(repo, "甲", "100")
    numbers = [f"ABC-00{n}" for n in range(1, 8)]
    limited = ["TKABC-001", "TKABC-002"]
    works = [SeriesWork(number=n, title=f"标题 {n}", release="2026-01-01") for n in numbers]
    works += [SeriesWork(number=n, title="限定版", release="2026-01-01") for n in limited]
    await repo.apply_series_works(catalog_id, works)

    await _add_video(repo, "TKABC-001")  # 只有限定版
    await _add_video(repo, "ABC-002")  # 正片和限定版都有
    await _add_video(repo, "TKABC-002")
    await _add_video(repo, "abc-003")  # 只有正片 (番号大小写不敏感)
    await repo.upsert_metadata("ABC-004", series="甲")  # 只有资料
    await repo.upsert_metadata("ABC-005", series="甲")  # 资料 + 115
    await _add_cloud_file(repo, "ABC-005")
    gone = await repo.upsert_metadata("ABC-006", series="甲")  # 弃置 + 115
    assert gone.id is not None
    await repo.apply_metadata_discard(gone.id, DiscardRecord(), [])
    await _add_cloud_file(repo, "ABC-006")
    await _add_cloud_file(repo, "ABC-007")  # 115 上有但片库没有资料

    series_id = await _series_id(repo, "甲")
    progress = (await repo.series_catalog_progress([series_id]))[series_id]

    assert progress == SeriesProgress(owned=5, total=7)  # 001 002 003 005 006
    assert progress.owned <= progress.total


@pytest.mark.parametrize(
    ("plain", "other", "other_title"),
    [
        pytest.param("STARS-228", "STARSBD-228", "{title}（ブルーレイディスク）", id="bluray"),
        pytest.param("SHK-612", "SHKD-612", "{title}", id="suffix-d"),
        pytest.param("ABCD-344", "ABCD-344-V", "【特典版】{title}", id="special"),
        pytest.param("ABCD-500", "RENT-042", "{title}", id="rental-twin"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_owning_a_classified_edition_counts_for_its_film(
    repo: Repository, plain: str, other: str, other_title: str
) -> None:
    """种类判定认出的版本 (带原片番号) 也归到正片: 只拥有版本算 1, 版本本身不进总数."""
    title = "温泉旅館で過ごす特別な二日間の記録"
    await repo.upsert_metadata(plain, series="甲")
    catalog_id = await _link(repo, "甲", "100")
    works = [
        SeriesWork(number=plain, title=title, release="2026-01-01"),
        SeriesWork(number=other, title=other_title.format(title=title), release="2026-02-01"),
    ]
    await repo.apply_series_works(catalog_id, works)
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    [edition] = [row.work for row in detail.works if row.work.number == other]
    assert edition.id is not None
    await repo.set_series_work_kind(edition.id, SeriesWorkKind.EDITION, original=plain)
    await _add_video(repo, other)

    series_id = await _series_id(repo, "甲")

    assert (await repo.series_catalog_progress([series_id]))[series_id] == SeriesProgress(owned=1, total=1)


async def _film(repo: Repository, number: str, release: str, *, series: str = "甲", variant: str = "") -> int:
    film = await repo.upsert_metadata(
        number,
        variant=variant,
        series=series,
        release=release,
        poster_urls=[f"https://img.example/{number}{variant}.jpg"],
    )
    assert film.id is not None
    return film.id


@pytest.mark.asyncio(loop_scope="function")
async def test_mosaic_takes_the_four_latest_kept_films(repo: Repository) -> None:
    for year in range(2020, 2024):
        await _film(repo, f"M-{year}", f"{year}-01-01")
    await _film(repo, "M-2023", "2023-01-01", variant="2009")  # 同号兄弟条目只占一格
    gone = await _film(repo, "M-2030", "2030-01-01")
    await repo.apply_metadata_discard(gone, DiscardRecord(), [])
    series_id = await _series_id(repo, "甲")

    cover = (await repo.facet_covers(FacetKind.SERIES, [series_id]))[series_id]

    assert [url.rsplit("/", 1)[1][:6] for url in cover.mosaic_urls] == ["M-2023", "M-2022", "M-2021", "M-2020"]
    assert cover.poster_url == cover.mosaic_urls[0]
    films = (await repo.latest_series_films(["甲"]))["甲"]
    assert [film.number for film in films] == ["M-2023", "M-2022", "M-2021", "M-2020"]
    (row,), _ = await repo.series_shelf(sort_by=SeriesShelfSort.NAME, order=SortOrder.ASC)
    assert row.latest_number == "M-2023"


@pytest.mark.asyncio(loop_scope="function")
async def test_fewer_than_four_films_keeps_the_latest_one(repo: Repository) -> None:
    for year in range(2020, 2023):
        await _film(repo, f"M-{year}", f"{year}-01-01")
    series_id = await _series_id(repo, "甲")

    cover = (await repo.facet_covers(FacetKind.SERIES, [series_id]))[series_id]

    assert (cover.number, cover.mosaic_urls) == ("M-2022", ())


@pytest.mark.asyncio(loop_scope="function")
async def test_rental_with_shifted_hyphen_is_not_a_second_film(repo: Repository) -> None:
    """(fork) Q476: 租赁版番号只差短横线位置, 不另算一部, 补全页也不把它列成「缺」的正片."""
    title = "温泉旅館で過ごす特別な二日間の記録"
    await repo.upsert_metadata("T28-523", series="甲")
    catalog_id = await _link(repo, "甲", "100")
    works = [
        SeriesWork(number="T28-523", content_id="55t2800523", title=title, release="2026-01-31"),
        SeriesWork(number="T-28523", content_id="55t28523r", title=title, release="2026-01-26"),
    ]
    await repo.apply_series_works(catalog_id, works)
    await _add_video(repo, "T28-523")

    series_id = await _series_id(repo, "甲")

    assert (await repo.series_catalog_progress([series_id]))[series_id] == SeriesProgress(owned=1, total=1)
    [summary] = [s for s in await repo.list_series_catalog_summaries() if s.catalog.id == catalog_id]
    assert summary.total == 1
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.limited for row in detail.works} == {"T28-523": False, "T-28523": True}


@pytest.mark.asyncio(loop_scope="function")
async def test_a_work_listed_only_as_limited_is_in_neither_number(repo: Repository) -> None:
    """(Q298, 用户 12-29「照补全页」) 清单只列了限定版的作品, N 和 X 都不算; 没有清单的系列没有 N/X."""
    await repo.upsert_metadata("ABC-001", series="甲")
    await repo.upsert_metadata("XYZ-001", series="乙")
    catalog_id = await _link(repo, "甲", "100")
    works = [SeriesWork(number="ABC-001", title="正片", release="2026-01-01")]
    works.append(SeriesWork(number="TKABC-009", title="【数量限定】限定版", release="2026-01-01"))
    await repo.apply_series_works(catalog_id, works)
    await _add_video(repo, "TKABC-009")

    ids = [await _series_id(repo, name) for name in ("甲", "乙")]

    assert await repo.series_catalog_progress(ids) == {ids[0]: SeriesProgress(owned=0, total=1)}


@pytest.mark.asyncio(loop_scope="function")
async def test_mosaic_skips_newer_films_without_a_poster(repo: Repository) -> None:
    """(Q299) 2x2 取有海报的最新 4 部: 更新但没有海报的片不占格."""
    for year in range(2020, 2024):
        await _film(repo, f"M-{year}", f"{year}-01-01")
    await repo.upsert_metadata("M-2029", series="甲", release="2029-01-01")
    series_id = await _series_id(repo, "甲")

    cover = (await repo.facet_covers(FacetKind.SERIES, [series_id]))[series_id]

    assert [url.rsplit("/", 1)[1][:6] for url in cover.mosaic_urls] == ["M-2023", "M-2022", "M-2021", "M-2020"]
