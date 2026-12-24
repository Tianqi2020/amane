"""系列补全清单的读写: 关联、合并刷新、按番号现算状态、已看标记."""

from typing import TYPE_CHECKING
from zlib import crc32

import pytest

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_facets import WorkSource
from amane.db.models import SeriesKindSource, SeriesWorkKind, SeriesWorkStatus
from amane.db.repos import WorkDetailUpdate, WorkTraitsUpdate

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _seed_number(name: str) -> str:
    return f"SEED-{crc32(name.encode()):010d}"


async def _series_id(repo: Repository, name: str) -> int:
    """建一部属于该系列的影片, 返回系列实体 id (系列实体随影片写入自动建立)."""
    await repo.upsert_metadata(_seed_number(name), series=name)
    refs = await repo.list_series_without_catalog()
    return next(ref.id for ref in refs if ref.name == name)


async def _link(repo: Repository, name: str, dmm_id: str = "100") -> tuple[int, int]:
    """建系列并关联清单; 建系列用的影片随后删掉, 不然它会作为「一览没列出的影片」出现在清单里."""
    series_id = await _series_id(repo, name)
    catalog = await repo.link_series_catalog(series_id, dmm_id, name)
    assert catalog.id is not None
    seed = await repo.get_metadata_by_number(_seed_number(name))
    assert seed is not None and seed.id is not None
    await repo.delete_metadata(seed.id)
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
    """同一 DMM 系列 ID 只有一张清单, 名字不同的本地系列 (全半角差异已在写库时归一, 不算) 都关联上去."""
    first = await _series_id(repo, "系列 A")
    second = await _series_id(repo, "系列 A (旧名)")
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
    emptied = await _series_id(repo, "已空")
    await repo.mark_series_unresolved(emptied, "没有线索")
    await repo.upsert_metadata(f"SEED-{crc32('已空'.encode()):010d}", series="别的系列")  # 名下的片改了系列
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


@pytest.mark.asyncio(loop_scope="function")
async def test_subscribe_and_unsubscribe(repo: Repository) -> None:
    _, one = await _link(repo, "系列甲", "100")
    _, two = await _link(repo, "系列乙", "200")
    assert await repo.list_series_catalog_ids(subscribed_only=True) == []
    assert await repo.set_series_catalogs_subscribed([one, 9999], True) == 1
    assert await repo.set_series_catalogs_subscribed([one], True) == 0  # 已订阅, 不重复计
    first = (await repo.get_series_catalog(one)).subscribed_at  # type: ignore[union-attr]
    assert first is not None
    await repo.set_series_catalogs_subscribed([one], True)
    assert (await repo.get_series_catalog(one)).subscribed_at == first  # type: ignore[union-attr]
    assert await repo.list_series_catalog_ids(subscribed_only=True) == [one]
    assert await repo.list_series_catalog_ids() == [one, two]
    assert await repo.set_series_catalogs_subscribed([], True) == 0
    assert await repo.set_series_catalogs_subscribed([one, two], False) == 1
    assert (await repo.get_series_catalog(one)).subscribed_at is None  # type: ignore[union-attr]
    summaries = await repo.list_series_catalog_summaries()
    assert all(s.catalog.subscribed_at is None for s in summaries)


@pytest.mark.asyncio(loop_scope="function")
async def test_alerts_only_subscribed_new_and_missing(repo: Repository) -> None:
    _, one = await _link(repo, "系列甲", "100")
    _, two = await _link(repo, "系列乙", "200")
    await repo.upsert_metadata("A-2")  # 只有资料
    await repo.apply_series_works(one, _works("A-1"))
    await repo.apply_series_works(two, _works("B-1"))
    await repo.apply_series_works(one, _works("A-1", "A-2", "A-3"))
    await repo.apply_series_works(two, _works("B-1", "B-2"))

    assert await repo.count_series_alerts() == 0
    await repo.set_series_catalogs_subscribed([one], True)
    alerts, total = await repo.list_series_alerts()
    assert total == 1 and await repo.count_series_alerts() == 1
    assert [a.work.number for a in alerts] == ["A-3"]
    assert alerts[0].catalog_id == one and [s.name for s in alerts[0].series] == ["系列甲"]

    # 补上资料后不再算「没有」; 取消订阅后消失但 is_new 保留.
    await repo.upsert_metadata("A-3")
    assert await repo.count_series_alerts() == 0
    await repo.set_series_catalogs_subscribed([one], False)
    await repo.set_series_catalogs_subscribed([two], True)
    assert [a.work.number for a in (await repo.list_series_alerts())[0]] == ["B-2"]


@pytest.mark.asyncio(loop_scope="function")
async def test_alert_order_and_paging(repo: Repository) -> None:
    _, one = await _link(repo, "系列甲", "100")
    await repo.apply_series_works(one, _works("A-1"))
    await repo.apply_series_works(one, _works("A-1", "A-2", "A-3", "A-4"))
    await repo.set_series_catalogs_subscribed([one], True)
    alerts, total = await repo.list_series_alerts(limit=2, offset=0)
    rest, _ = await repo.list_series_alerts(limit=2, offset=2)
    assert total == 3 and len(alerts) == 2 and len(rest) == 1
    assert {a.work.number for a in [*alerts, *rest]} == {"A-2", "A-3", "A-4"}


@pytest.mark.asyncio(loop_scope="function")
async def test_mark_seen_by_work_ids(repo: Repository) -> None:
    _, one = await _link(repo, "系列甲", "100")
    await repo.apply_series_works(one, _works("A-1"))
    await repo.apply_series_works(one, _works("A-1", "A-2", "A-3"))
    await repo.set_series_catalogs_subscribed([one], True)
    alerts, _ = await repo.list_series_alerts()
    first = alerts[0].work.id
    assert first is not None
    assert await repo.mark_series_works_seen(work_ids=[first, 9999]) == 1
    assert await repo.count_series_alerts() == 1
    assert await repo.mark_series_works_seen(work_ids=[first]) == 0
    assert await repo.mark_series_works_seen() == 1  # 都不给 = 全部


@pytest.mark.asyncio(loop_scope="function")
async def test_alerts_skip_limited_editions(repo: Repository) -> None:
    """FANZA 限定版 (主作品也在清单里) 不提醒; 单独出现的 DK 番号照常提醒."""
    _, one = await _link(repo, "系列甲", "100")
    await repo.apply_series_works(one, _works("XVSR-1"))
    await repo.apply_series_works(one, _works("XVSR-1", "XVSR-2", "DKXVSR-2", "TKXVSR-2", "DKABC-9"))
    await repo.set_series_catalogs_subscribed([one], True)
    alerts, total = await repo.list_series_alerts()
    assert total == 2 and await repo.count_series_alerts() == 2
    assert {a.work.number for a in alerts} == {"XVSR-2", "DKABC-9"}


@pytest.mark.asyncio(loop_scope="function")
async def test_other_editions_are_folded_under_base_and_not_counted(repo: Repository) -> None:
    """蓝光 / DOD / 限定套装是基础作品的其它形态: 标 limited、不计数, 基础作品名下列出; 刷新后按新规则重算."""
    _, catalog_id = await _link(repo, "系列甲")
    # 先按旧来源写入 (没有 content_id): 当作独立作品
    await repo.apply_series_works(catalog_id, [SeriesWork(number="START-371"), SeriesWork(number="START-371-EC")])
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number for row in detail.works if row.limited} == {"START-371-EC"}  # 番号写法即可识别

    await repo.apply_series_works(
        catalog_id,
        [
            SeriesWork(number="START-371", content_id="1start00371", title="本篇"),
            SeriesWork(number="START-371-EC", content_id="1start371ec", title="【数量限定】套装"),
            SeriesWork(number="SONE-251BOD", content_id="sone251bod", title="x （BOD）"),
            SeriesWork(number="TKA-001", content_id="tka001", title="普通作品"),
        ],
    )
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    rows = {row.work.number: row for row in detail.works}
    assert rows["START-371-EC"].limited and rows["START-371-EC"].edition is not None
    assert rows["START-371-EC"].edition.base == "START-371"
    assert [(w.number, e.form) for w, e in rows["START-371"].other_editions] == [("START-371-EC", "ec")]
    assert rows["SONE-251BOD"].limited  # 基础不在清单里, 标题有标记: 照样标形态
    assert not rows["TKA-001"].limited and not rows["START-371"].limited
    summary = (await repo.list_series_catalog_summaries())[0]
    assert (summary.total, summary.limited) == (2, 2)


async def _classified(repo: Repository, catalog_id: int, **kinds: SeriesWorkKind) -> None:
    """把清单里这些番号 (键里的 _ 换成 -) 记成指定种类, 模拟分类任务的结果."""
    by_number = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    for number, kind in kinds.items():
        work = by_number[number.replace("_", "-")]
        assert work.id is not None
        await repo.set_series_work_kind(work.id, kind)


@pytest.mark.asyncio(loop_scope="function")
async def test_non_original_works_are_not_counted_and_not_alerted(repo: Repository) -> None:
    """分割版 / 合集 / 重发 / 版本不进有视频、只有资料、没有、新、总数, 也不进新片提醒; 只计入「非正片」部数."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.upsert_metadata("A-1")  # 只有资料
    await repo.apply_series_works(catalog_id, _works("A-1"))
    await repo.apply_series_works(catalog_id, _works("A-1", "A-2", "A-3", "A-4", "A-5", "A-6"))
    await _classified(
        repo,
        catalog_id,
        A_3=SeriesWorkKind.SPLIT,
        A_4=SeriesWorkKind.COMPILATION,
        A_5=SeriesWorkKind.REISSUE,
        A_6=SeriesWorkKind.EDITION,
    )
    await repo.set_series_catalogs_subscribed([catalog_id], True)

    summary = (await repo.list_series_catalog_summaries())[0]
    assert (summary.total, summary.limited, summary.new) == (2, 4, 1)  # A-1 / A-2 是正片; 只有 A-2 是新的
    assert summary.counts == {SeriesWorkStatus.METADATA_ONLY: 1, SeriesWorkStatus.MISSING: 1}
    assert [a.work.number for a in (await repo.list_series_alerts())[0]] == ["A-2"]
    assert await repo.count_series_alerts() == 1

    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.limited for row in detail.works} == {
        "A-1": False,
        "A-2": False,
        "A-3": True,
        "A-4": True,
        "A-5": True,
        "A-6": True,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_kind_can_bring_a_work_back_into_the_counts(repo: Repository) -> None:
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("A-1", "A-2"))
    await _classified(repo, catalog_id, A_2=SeriesWorkKind.SPLIT)
    assert (await repo.list_series_catalog_summaries())[0].total == 1
    await _classified(repo, catalog_id, A_2=SeriesWorkKind.ORIGINAL)
    assert (await repo.list_series_catalog_summaries())[0].total == 2
    work = next(w for w in await repo.list_series_catalog_works(catalog_id) if w.number == "A-2")
    assert (work.kind_source, work.kind_reason) == (SeriesKindSource.MANUAL, "人工指定")


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_keeps_the_kind_columns(repo: Repository) -> None:
    """刷新清单 (合并来源数据) 不动作品已有的种类与片长."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("A-1"))
    await _classified(repo, catalog_id, A_1=SeriesWorkKind.COMPILATION)
    await repo.save_series_work_traits(
        [
            WorkTraitsUpdate(
                work_id=(await repo.list_series_catalog_works(catalog_id))[0].id or 0,
                runtime_mins=300,
                category_ids=[6003],
            )
        ]
    )
    await repo.apply_series_works(catalog_id, _works("A-1"))
    (work,) = await repo.list_series_catalog_works(catalog_id)
    assert (work.kind, work.runtime_mins, work.category_ids, work.traits_checked) == (
        SeriesWorkKind.COMPILATION,
        300,
        [6003],
        True,
    )


# --- (fork) MGStage 一览并入与来源网站筛选 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_mgstage_listing_merges_by_site(repo: Repository) -> None:
    """MGStage 一览按网站记 ``listed_on``: 只补 DMM 行缺的字段, 首次并入不算新片, 之后新出现的算; 下架只改自己网站的标记."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, [SeriesWork(number="AB-001", title="DMM 标题"), *_works("AB-002")])
    mgs = [
        SeriesWork(number="224AB-001", title="MGS 标题", release="2020-01-01", cover_url="https://img/mgs1.jpg"),
        SeriesWork(number="AB-003", title="只在 MGS"),
    ]

    assert await repo.apply_series_works(catalog_id, mgs, site=WorkSource.MGSTAGE) == 1
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert rows["AB-001"].listed_on == {"dmm": True, "mgstage": True}
    assert (rows["AB-001"].title, rows["AB-001"].release, rows["AB-001"].cover_url) == (
        "DMM 标题",
        "2020-01-01",
        "https://img/mgs1.jpg",
    )
    assert rows["AB-002"].listed_on == {"dmm": True}
    assert (rows["AB-003"].listed_on, rows["AB-003"].is_new) == ({"mgstage": True}, False)
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.mgstage_initialized and catalog.initialized

    # 第二次: AB-003 从 MGStage 下架, 新出现 AB-004.
    await repo.apply_series_works(catalog_id, [mgs[0], SeriesWork(number="AB-004")], site=WorkSource.MGSTAGE)
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert (rows["AB-003"].listed_on, rows["AB-003"].in_source) == ({"mgstage": False}, False)
    assert (rows["AB-004"].listed_on, rows["AB-004"].is_new) == ({"mgstage": True}, True)

    # DMM 再刷新: 不动 MGStage 的标记, 只在 MGStage 有的作品照旧在源; DMM 下架 AB-002.
    await repo.apply_series_works(catalog_id, [SeriesWork(number="AB-001", title="DMM 新标题")])
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert (rows["AB-001"].title, rows["AB-001"].listed_on) == ("DMM 新标题", {"dmm": True, "mgstage": True})
    assert (rows["AB-002"].listed_on, rows["AB-002"].in_source) == ({"dmm": False}, False)
    assert (rows["AB-004"].listed_on, rows["AB-004"].in_source) == ({"mgstage": True}, True)


@pytest.mark.asyncio(loop_scope="function")
async def test_source_view_counts_default_and_choice(repo: Repository) -> None:
    """来源网站与画面形态各自计数; 没选过显示正片部数多的网站, 选过就记在清单上; 没显示的不计数也不提醒."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works("AB-001"))
    await repo.apply_series_works(
        catalog_id, [SeriesWork(number=n) for n in ("AB-001", "CD-001", "CD-002")], site=WorkSource.MGSTAGE
    )
    await repo.set_series_catalogs_subscribed([catalog_id], True)
    await repo.apply_series_works(
        catalog_id, [SeriesWork(number=n) for n in ("AB-001", "CD-001", "CD-002", "CD-003")], site=WorkSource.MGSTAGE
    )

    [summary] = await repo.list_series_catalog_summaries()
    assert summary.view.sources.counts == {WorkSource.DMM: 1, WorkSource.MGSTAGE: 4}
    assert (summary.view.sources.shown, summary.view.sources.chosen) == (frozenset({WorkSource.MGSTAGE}), False)
    assert (summary.total, summary.new, await repo.count_series_alerts()) == (4, 1, 1)

    assert await repo.set_series_catalog_sources(catalog_id, [WorkSource.DMM])
    [summary] = await repo.list_series_catalog_summaries()
    assert (summary.view.sources.shown, summary.view.sources.chosen) == (frozenset({WorkSource.DMM}), True)
    assert (summary.total, summary.new, await repo.count_series_alerts()) == (1, 0, 0)  # 新片 CD-003 只在 MGStage
    detail = await repo.get_series_catalog_detail(catalog_id)
    assert detail is not None
    assert {row.work.number: row.sources for row in detail.works}["AB-001"] == {WorkSource.DMM, WorkSource.MGSTAGE}

    assert await repo.set_series_catalog_sources(catalog_id, None)
    assert not await repo.set_series_catalog_sources(999, [WorkSource.DMM])
    [summary] = await repo.list_series_catalog_summaries()
    assert summary.view.sources.shown == frozenset({WorkSource.MGSTAGE})


@pytest.mark.asyncio(loop_scope="function")
async def test_mgstage_hints_and_details(repo: Repository) -> None:
    """检索键线索取关联系列名下影片的 MGStage 快照系列名 (多的在前); 详情只补只在 MGStage 有、没有发售日的作品, 发售日不覆盖已有值, 片长以详情页为准."""
    _, catalog_id = await _link(repo, "系列甲")
    await repo.upsert_metadata("224AB-001", series="系列甲", raw={"mgstage": {"series": "系列甲 MGS"}})
    await repo.upsert_metadata("AB-002", series="系列甲", raw={"mgstage": {"series": "系列甲 MGS"}})
    await repo.upsert_metadata("AB-003", series="系列甲", raw={"mgstage": {"series": "别名"}, "dmm": {"series": "x"}})
    await repo.upsert_metadata("XY-001", series="别的系列", raw={"mgstage": {"series": "无关"}})

    hints = await repo.series_catalog_mgstage_hints(catalog_id)
    assert hints.names == ["系列甲 MGS", "别名"]
    assert {"AB-001", "AB-002", "AB-003"} <= hints.numbers and "XY-001" not in hints.numbers
    assert (await repo.series_catalog_mgstage_hints(999)).names == []

    await repo.apply_series_works(catalog_id, _works("AB-001"))
    await repo.apply_series_works(
        catalog_id,
        [SeriesWork(number="AB-001"), SeriesWork(number="CD-001"), SeriesWork(number="CD-002", release="2021-01-01")],
        site=WorkSource.MGSTAGE,
    )
    todo = await repo.list_mgstage_only_without_release(catalog_id, 10)
    assert [w.number for w in todo] == ["CD-001"]
    assert todo[0].id is not None
    await repo.save_series_work_details(
        [WorkDetailUpdate(todo[0].id, "2022-02-02", 120), WorkDetailUpdate(9999, "x", 1)]
    )
    await repo.save_series_work_details(
        [WorkDetailUpdate(todo[0].id, "2030-01-01", 60)]
    )  # 发售日不覆盖; 片长以详情页为准
    rows = {w.number: w for w in await repo.list_series_catalog_works(catalog_id)}
    assert (rows["CD-001"].release, rows["CD-001"].runtime_mins) == ("2022-02-02", 60)
    assert await repo.list_mgstage_only_without_release(catalog_id, 10) == []

    await repo.set_series_catalog_mgstage(catalog_id, "系列甲 MGS_0")
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.mgstage_series == "系列甲 MGS_0"
