"""系列补全清单的读写: 关联、合并刷新、按番号现算状态、已看标记."""

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.models import SeriesWork
from amane.db.models import SeriesWorkStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _series_id(repo: Repository, name: str) -> int:
    """建一部属于该系列的影片, 返回系列实体 id (系列实体随影片写入自动建立)."""
    await repo.upsert_metadata(f"SEED-{abs(hash(name)) % 1000:03d}", series=name)
    refs = await repo.list_series_without_catalog()
    return next(ref.id for ref in refs if ref.name == name)


async def _link(repo: Repository, name: str, dmm_id: str = "100") -> tuple[int, int]:
    series_id = await _series_id(repo, name)
    catalog = await repo.link_series_catalog(series_id, dmm_id, name)
    assert catalog.id is not None
    return series_id, catalog.id


def _works(*numbers: str) -> list[SeriesWork]:
    return [SeriesWork(number=n, title=f"标题 {n}", release="2026-01-01") for n in numbers]


@pytest.mark.asyncio(loop_scope="function")
async def test_series_without_catalog_needs_films_and_no_link(repo: Repository) -> None:
    """只列名下有影片、还没关联清单的系列; 解析失败的继续列出, 关联清单后不再列出."""
    await repo.upsert_metadata("AAA-001", series="系列甲")
    await repo.upsert_metadata("BBB-001", series="系列乙")
    await repo.upsert_metadata("CCC-001")  # 无系列
    names = {ref.name for ref in await repo.list_series_without_catalog()}
    assert names == {"系列甲", "系列乙"}

    by_name = {ref.name: ref.id for ref in await repo.list_series_without_catalog()}
    await repo.mark_series_unresolved(by_name["系列甲"], "未找到")
    assert {ref.name for ref in await repo.list_series_without_catalog()} == {"系列甲", "系列乙"}
    assert await repo.get_series_link_error(by_name["系列甲"]) == "未找到"
    assert await repo.get_series_catalog_id(by_name["系列甲"]) is None

    catalog = await repo.link_series_catalog(by_name["系列甲"], "100", "系列甲")
    assert {ref.name for ref in await repo.list_series_without_catalog()} == {"系列乙"}
    assert await repo.get_series_catalog_id(by_name["系列甲"]) == catalog.id
    assert await repo.get_series_link_error(by_name["系列甲"]) is None  # 解析成功后原因清掉


@pytest.mark.asyncio(loop_scope="function")
async def test_two_local_series_share_one_catalog(repo: Repository) -> None:
    """同一 DMM 系列 ID 只有一张清单, 名字写法不同的本地系列都关联上去."""
    first = await _series_id(repo, "系列 A")
    second = await _series_id(repo, "系列　A")
    one = await repo.link_series_catalog(first, "100", "系列 A")
    two = await repo.link_series_catalog(second, "100", "别名")
    assert one.id == two.id
    assert two.name == "系列 A"  # 已有清单不被后来者改名
    summaries = await repo.list_series_catalog_summaries()
    assert len(summaries) == 1
    assert {s.id for s in summaries[0].series} == {first, second}


@pytest.mark.asyncio(loop_scope="function")
async def test_first_refresh_is_not_new_later_ones_are(repo: Repository) -> None:
    _, catalog_id = await _link(repo, "系列甲")
    assert await repo.apply_series_works(catalog_id, _works("A-1", "A-2")) == 2
    assert await repo.apply_series_works(catalog_id, _works("A-1", "A-2", "A-3", "a-3")) == 1  # 同号不分大小写只算一次
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.work.is_new for row in detail.works} == {"A-1": False, "A-2": False, "A-3": True}
    assert detail.catalog.initialized
    assert detail.catalog.refresh_error is None
    assert detail.catalog.refreshed_at is not None

    assert await repo.mark_series_works_seen([catalog_id]) == 1
    assert await repo.mark_series_works_seen() == 0
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None and not any(row.work.is_new for row in detail.works)


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_never_deletes_and_marks_gone_works(repo: Repository) -> None:
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("A-1", "A-2"))
    await repo.apply_series_works(catalog_id, [SeriesWork(number="A-2", title="新标题")])
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    rows = {row.work.number: row.work for row in detail.works}
    assert set(rows) == {"A-1", "A-2"}
    assert (rows["A-1"].in_source, rows["A-2"].in_source) == (False, True)
    assert rows["A-2"].title == "新标题"
    assert rows["A-2"].release == "2026-01-01"  # 来源这次没给的字段保留旧值

    await repo.apply_series_works(catalog_id, _works("A-1"))  # 来源又给出了, 恢复
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.work.in_source for row in detail.works} == {"A-1": True, "A-2": False}


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_error_keeps_works_and_success_clears_it(repo: Repository) -> None:
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("A-1"))
    await repo.record_series_refresh_error(catalog_id, "超时")
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error == "超时"
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None and [row.work.number for row in detail.works] == ["A-1"]
    await repo.apply_series_works(catalog_id, _works("A-1"))
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error is None


@pytest.mark.asyncio(loop_scope="function")
async def test_status_is_computed_from_metadata_and_files(repo: Repository) -> None:
    """有视频 / 只有资料 / 没有, 番号不分大小写; 状态不落库, 文件被移除后下次读取即变."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("OWN-001", "META-002", "GONE-003", "LOWER-004"))
    owned = await repo.upsert_metadata("OWN-001")
    await repo.upsert_metadata("META-002")
    await repo.upsert_metadata("lower-004")
    library = await repo.create_library(name="lib", path="/lib")
    assert owned.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path="/lib/OWN-001.mp4", metadata_id=owned.id)

    async def statuses() -> dict[str, SeriesWorkStatus]:
        detail = await repo.get_series_catalog_detail(catalog_id)
        assert detail is not None
        return {row.work.number: row.status for row in detail.works}

    assert await statuses() == {
        "OWN-001": SeriesWorkStatus.OWNED,
        "META-002": SeriesWorkStatus.METADATA_ONLY,
        "GONE-003": SeriesWorkStatus.MISSING,
        "LOWER-004": SeriesWorkStatus.METADATA_ONLY,
    }
    assert media.id is not None
    await repo.delete_media_file(media.id)
    assert (await statuses())["OWN-001"] is SeriesWorkStatus.METADATA_ONLY


@pytest.mark.asyncio(loop_scope="function")
async def test_summaries_count_and_order_by_gap(repo: Repository) -> None:
    _, small = await _link(repo, "缺得少", "1")
    _, big = await _link(repo, "缺得多", "2")
    await repo.apply_series_works(small, _works("S-1", "S-2"))
    await repo.apply_series_works(big, _works("B-1", "B-2", "B-3", "B-4"))
    await repo.apply_series_works(big, _works("B-1", "B-2", "B-3", "B-5"))  # B-4 下架, B-5 新出
    owned = await repo.upsert_metadata("B-1")
    await repo.upsert_metadata("B-2")
    await repo.upsert_metadata("S-1")
    library = await repo.create_library(name="lib", path="/lib")
    assert owned.id is not None and library.id is not None
    await repo.create_media_file(library.id, path="/lib/B-1.mp4", metadata_id=owned.id)

    summaries = await repo.list_series_catalog_summaries()

    assert [s.catalog.id for s in summaries] == [big, small]
    top, bottom = summaries
    # B-3, B-5 缺; B-4 来源已无, 不算缺口但仍计入总数.
    assert top.counts[SeriesWorkStatus.OWNED] == 1
    assert top.counts[SeriesWorkStatus.METADATA_ONLY] == 1
    assert top.counts[SeriesWorkStatus.MISSING] == 2
    assert (top.new, top.total) == (1, 5)
    assert (bottom.counts[SeriesWorkStatus.METADATA_ONLY], bottom.counts[SeriesWorkStatus.MISSING]) == (1, 1)
    assert (bottom.new, bottom.total) == (0, 2)


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_listing_and_orphan_cleanup(repo: Repository) -> None:
    series_id = await _series_id(repo, "未找到")
    await repo.mark_series_unresolved(series_id, "没有线索")
    unresolved = await repo.list_unresolved_series()
    assert [(row.series.name, row.error) for row in unresolved] == [("未找到", "没有线索")]

    await repo.link_series_catalog(series_id, "9", "未找到")
    assert await repo.list_unresolved_series() == []

    unknown = 999_999
    assert await repo.get_series_ref(unknown) is None
    assert await repo.get_series_catalog(unknown) is None
    assert await repo.get_series_catalog_detail(unknown) is None
    assert await repo.apply_series_works(unknown, _works("X-1")) == 0
    await repo.record_series_refresh_error(unknown, "无此清单")  # 不抛错


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_entries_count_once(repo: Repository) -> None:
    """同号两部片各有一个条目 (variant 区分) 时, 清单里该作品仍只出一行, 状态取最好的, 计数不虚高."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("TWO-001", "ONE-002"))
    await repo.upsert_metadata("TWO-001")
    sibling = await repo.upsert_metadata("TWO-001", variant="2009")
    library = await repo.create_library(name="lib", path="/lib")
    assert sibling.id is not None and library.id is not None
    await repo.create_media_file(library.id, path="/lib/TWO-001.mp4", metadata_id=sibling.id)

    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert [(row.work.number, row.status) for row in detail.works if row.work.number == "TWO-001"] == [
        ("TWO-001", SeriesWorkStatus.OWNED)
    ]
    (summary,) = await repo.list_series_catalog_summaries()
    assert summary.total == 2
    assert summary.counts[SeriesWorkStatus.OWNED] == 1
    assert summary.counts[SeriesWorkStatus.MISSING] == 1
