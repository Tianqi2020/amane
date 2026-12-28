"""孤儿分类实体: 判定 (被引用 / 用户动过) 与删除."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, update
from sqlmodel import col, select
from structlog.testing import capture_logs

from amane.config.manager import HotSettings
from amane.db.actor_film_index import ActorFilmIndex
from amane.db.actor_page_index import MERGED, actor_page_index
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorSiteRetry,
    ActorUserTag,
    CostarRecord,
    CostarStatus,
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    MetadataActor,
    MetadataTag,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    Publisher,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    Studio,
    Tag,
    Task,
    TaskStatus,
    TaskType,
)
from amane.db.performer_flag_models import ActorPerformerFlag
from amane.db.repo_types import MetadataFacetChange, WriteMode
from amane.db.repos import OrphanCleanupBusy, RetrySites
from amane.db.repos.base import acquire_write_lock
from amane.db.repos.orphans import OrphanKindScan, prune_recorded, scan_orphans
from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord
from amane.enums import ActorGender, MetadataField
from amane.handlers.actor_retry import retrying_sites
from amane.operator_context import as_task
from amane.undo import Staged, UndoWriteError, capture, staged
from amane.undo.rows import find_row, insert_row


def _must_str(value: str | None) -> str:
    assert value is not None
    return value


def _must(value: int | None) -> int:
    assert value is not None
    return value


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def _names(repo: Repository, kind: FacetKind, *, keep_scraped: bool = False) -> dict[str, list[str]]:
    """整类清理的判定; ``keep_scraped`` 为影片写入时局部清理的口径 (刮削写入的演员资料与别名仍保护)."""
    async with repo._session() as session:
        [scan] = await scan_orphans(session, [kind], keep_scraped_actors=keep_scraped)
    return {"items": sorted(i.name for i in scan.items), "protected": sorted(scan.protected)}


async def _actor_scan(repo: Repository, *, keep_scraped: bool) -> OrphanKindScan:
    async with repo._session() as session:
        [scan] = await scan_orphans(session, [FacetKind.ACTOR], keep_scraped_actors=keep_scraped)
    return scan


@pytest.mark.asyncio(loop_scope="function")
async def test_referenced_entities_are_never_orphans(repo: Repository) -> None:
    await repo.upsert_metadata(
        "AAA-001", actors=["甲"], directors=["导甲"], tags=["标签甲"], studio="商甲", publisher="发甲", series="系甲"
    )
    await _add(repo, Actor(name="孤演员"), Tag(name="孤标签"), Studio(name="孤商"), Series(name="孤系列"))
    scans = {scan.kind: scan for scan in await repo.find_orphan_facets()}
    assert [i.name for i in scans[FacetKind.ACTOR].items] == ["孤演员"]
    assert [i.name for i in scans[FacetKind.TAG].items] == ["孤标签"]
    assert [i.name for i in scans[FacetKind.STUDIO].items] == ["孤商"]
    assert [i.name for i in scans[FacetKind.SERIES].items] == ["孤系列"]
    assert scans[FacetKind.DIRECTOR].items == []
    assert scans[FacetKind.PUBLISHER].items == []


@pytest.mark.asyncio(loop_scope="function")
async def test_json_reference_without_link_row_still_counts(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-002", tags=["仅真值"])
    assert meta.id is not None
    async with repo._write_session() as session:  # 名字在影片真值列里, 但关联表没有行
        await session.exec(delete(MetadataTag))
        await session.commit()
    assert (await _names(repo, FacetKind.TAG))["items"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_user_touched_entities_are_kept(repo: Repository) -> None:
    await _add(
        repo,
        Tag(name="收藏标签", is_favorite=True),
        Tag(name="规则标签"),
        Tag(name="普通标签"),
        Director(name="收藏导演", is_favorite=True),
        Studio(name="收藏商", is_favorite=True),
        Publisher(name="收藏发", is_favorite=True),
        Series(name="收藏系", is_favorite=True),
        FacetRule(kind=FacetKind.TAG, source_name="规则标签源", action=FacetRuleAction.ALIAS, target_name="规则标签"),
    )
    tag = await _names(repo, FacetKind.TAG)
    assert tag["items"] == ["普通标签"]
    assert tag["protected"] == ["facet_rule", "favorite"]
    for kind in (FacetKind.DIRECTOR, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES):
        got = await _names(repo, kind)
        assert got["items"] == [] and got["protected"] == ["favorite"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_touch_markers(repo: Repository) -> None:
    ut, _ = await repo.ensure_user_tags(["我的标签"])
    assert ut[0].id is not None
    await _add(
        repo,
        Actor(name="空白演员"),
        Actor(name="锁定演员", locked_fields=["image_urls"]),
        Actor(name="别名演员"),
        Actor(name="挂标签演员"),
        Actor(name="推送演员"),
    )
    actors = {a.name: a for a in await repo.get_actors_by_names(["别名演员", "挂标签演员", "推送演员"])}
    ids = {name: _must(actor.id) for name, actor in actors.items()}
    await _add(
        repo,
        ActorAlias(actor_id=ids["别名演员"], name="另一个名字"),
        ActorUserTag(actor_id=ids["挂标签演员"], user_tag_id=ut[0].id),
    )
    await repo.create_task(TaskType.ACTOR_PUSH, {"actor_ids": [ids["推送演员"]], "force": False})
    got = await _names(repo, FacetKind.ACTOR)
    assert got["items"] == ["别名演员", "空白演员"]  # (fork) 别名行是刮削写入的, 整类清理不算保护
    assert got["protected"] == ["actor_push", "locked_fields", "user_tag"]
    kept = await _names(repo, FacetKind.ACTOR, keep_scraped=True)
    assert kept["items"] == ["空白演员"]
    assert kept["protected"] == ["actor_push", "aliases", "locked_fields", "user_tag"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_referenced_through_alias_is_kept(repo: Repository) -> None:
    """演员改了展示名、关联还没重建: 影片真值列里的旧名是她的别名, 也没有别的演员以它为展示名, 算被引用."""
    await repo.upsert_metadata("AAA-003", actors=["旧名"])
    actor = (await repo.get_actors_by_names(["旧名"]))[0]
    actor_id = _must(actor.id)
    async with repo._write_session() as session:
        await session.exec(update(Actor).where(col(Actor.id) == actor_id).values(name="新名"))
        await session.exec(delete(MetadataActor).where(col(MetadataActor.actor_id) == actor_id))
        await session.commit()
    await _add(repo, ActorAlias(actor_id=actor_id, name="旧名"))
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR]))[0]
    assert scan.items == [] and scan.unreferenced == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_person_data_and_catalog_link_protect(repo: Repository) -> None:
    await _add(
        repo,
        Actor(name="有资料", raw={"javdb": {"name": "x"}}),
        Actor(name="有头像", image_urls=["http://x/a.jpg"]),
        Actor(name="有来源", field_sources={"birthday": "javdb"}),
        Actor(name="有外部ID", provider_ids={"javdb": "1"}),
        Actor(name="空档案"),
        Series(name="已关联清单"),
        Series(name="解析失败"),
        Series(name="无关联"),
    )
    catalog = SeriesCatalog(dmm_series_id="123", name="清单")
    await _add(repo, catalog)
    series = {s_.name: s_.id for s_ in (await repo.find_orphan_facets([FacetKind.SERIES]))[0].items}
    # 找不到 id 时 (已被保护) 直接查表.
    async with repo._session() as session:
        by_name = {s_.name: _must(s_.id) for s_ in (await session.exec(select(Series))).all()}
    assert catalog.id is not None and series
    await _add(
        repo,
        SeriesCatalogLink(series_id=by_name["已关联清单"], catalog_id=catalog.id),
        SeriesCatalogLink(series_id=by_name["解析失败"], catalog_id=None, error="x"),
    )
    # (fork) 整类清理: 刮削写入的人物资料不算保护 (用户 12-21); 影片写入时的局部清理照旧保护
    actors = await _names(repo, FacetKind.ACTOR)
    assert actors["items"] == ["有外部ID", "有头像", "有来源", "有资料", "空档案"]
    assert actors["protected"] == []
    kept = await _actor_scan(repo, keep_scraped=True)
    assert [i.name for i in kept.items] == ["空档案"]
    assert kept.protected == {"person_data": 4}
    got = await _names(repo, FacetKind.SERIES)
    assert got["items"] == ["无关联", "解析失败"]
    assert got["protected"] == ["series_catalog"]


@pytest.mark.asyncio(loop_scope="function")
async def test_only_requested_kinds_are_scanned(repo: Repository) -> None:
    await _add(repo, Tag(name="孤标签"), Studio(name="孤商"))
    scans = await repo.find_orphan_facets([FacetKind.STUDIO])
    assert [scan.kind for scan in scans] == [FacetKind.STUDIO]


@pytest.mark.asyncio(loop_scope="function")
async def test_find_does_not_modify_and_delete_removes_dependents(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-004", tags=["在用"])
    await _add(repo, Tag(name="孤标签"), Series(name="孤系列"), Actor(name="孤演员"))
    series = (await repo.find_orphan_facets([FacetKind.SERIES]))[0].items[0]
    await _add(repo, SeriesCatalogLink(series_id=series.id, catalog_id=None, error="x"))

    await repo.find_orphan_facets()
    async with repo._session() as session:
        assert len((await session.exec(select(Tag))).all()) >= 2  # 查找不删

    scans = {scan.kind: scan for scan in await repo.delete_orphan_facets()}
    assert [i.name for i in scans[FacetKind.TAG].items] == ["孤标签"]
    assert [i.name for i in scans[FacetKind.SERIES].items] == ["孤系列"]
    assert [i.name for i in scans[FacetKind.ACTOR].items] == ["孤演员"]
    async with repo._session() as session:
        assert [t.name for t in (await session.exec(select(Tag))).all()] == ["在用"]
        assert (await session.exec(select(SeriesCatalogLink))).all() == []
        assert (await session.exec(select(Actor).where(col(Actor.name) == "孤演员"))).all() == []
    # 再跑一遍没有可删的.
    assert all(not scan.items for scan in await repo.delete_orphan_facets())


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.RUNNING])
@pytest.mark.asyncio(loop_scope="function")
async def test_delete_refused_inside_transaction_when_any_task_active(repo: Repository, status: TaskStatus) -> None:
    await _add(repo, Tag(name="孤标签"))
    task = await repo.create_task(TaskType.CLEANUP, {"x": 1})  # 不是刮削 / 整理也算
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == task.id).values(status=status))
        await session.commit()
    with pytest.raises(OrphanCleanupBusy):
        await repo.delete_orphan_facets()
    assert (await _names(repo, FacetKind.TAG))["items"] == ["孤标签"]


@pytest.mark.asyncio(loop_scope="function")
async def test_placeholder_actors_without_films_are_orphans(repo: Repository) -> None:
    """Q236: 占位名演员 (``-`` 等, 刮不到资料、没有别名 / 锁 / 标签) 在影片重新合并后不再被引用时, 孤儿清理能覆盖到它们."""
    async with repo._write_session() as session:
        session.add_all([Actor(name="-"), Actor(name="---"), Actor(name="＊＊＊")])
        await session.commit()
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR]))[0]
    assert sorted(item.name for item in scan.items) == ["---", "-", "＊＊＊"] or {i.name for i in scan.items} >= {
        "-",
        "---",
        "＊＊＊",
    }
    await repo.delete_orphan_facets([FacetKind.ACTOR])
    assert await repo.get_actors_by_names(["-", "---", "＊＊＊"]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_flagged_performer_actor_is_protected_and_deletion_archives_rows(repo: Repository) -> None:
    """变性 / 伪娘类标记的演员没有影片也不当空条目清; 真删的实体整行 (含别名) 在结果里留档."""
    await _add(repo, Actor(name="被标记的演员"), Actor(name="普通空演员"), Publisher(name="空厂牌"))
    async with repo._session() as session:
        flagged_id = _must((await session.exec(select(Actor).where(col(Actor.name) == "被标记的演员"))).one().id)
        plain_id = _must((await session.exec(select(Actor).where(col(Actor.name) == "普通空演员"))).one().id)
    await _add(repo, ActorPerformerFlag(actor_id=flagged_id, level="confirmed"))
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR]))[0]
    assert [i.name for i in scan.items] == ["普通空演员"]
    assert scan.protected == {"performer_flag": 1}

    scans = {s.kind: s for s in await repo.delete_orphan_facets([FacetKind.ACTOR, FacetKind.PUBLISHER])}
    assert [i.id for i in scans[FacetKind.ACTOR].items] == [plain_id]
    records = (await repo.list_undo_records(kind="orphan_cleanup"))[0]
    assert sorted(r.title for r in records) == ["清掉空条目: 发行商 空厂牌", "清掉空条目: 演员 普通空演员"]
    async with repo._session() as session:
        assert [a.name for a in (await session.exec(select(Actor))).all()] == ["被标记的演员"]


@pytest.mark.parametrize(
    ("keep_scraped", "items", "person_data"),
    [
        # 局部清理: 男演员的资料与别名不保护; 女 / 未知性别的资料照旧保护, 带标记的男演员按资料保护
        (True, ["男有别名", "男有资料"], 3),
        # (fork) 整类清理 (用户 12-21): 女 / 未知性别的资料也不保护; 只有带标记的男演员仍按资料保护
        (False, ["女有资料", "未知有资料", "男有别名", "男有资料"], 1),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_male_actor_without_films_is_orphan_even_with_person_data(
    repo: Repository, keep_scraped: bool, items: list[str], person_data: int
) -> None:
    """没有影片引用的男演员 (NFO 只收女演员): 有人物资料、有 (刮削写入的) 别名也算孤儿; 有变性标记、有锁定的照旧保护."""
    await _add(
        repo,
        Actor(name="男有资料", gender=ActorGender.MALE, raw={"javdb": {"name": "x"}}, image_urls=["http://x/a.jpg"]),
        Actor(name="男有别名", gender=ActorGender.MALE),
        Actor(name="男被标记", gender=ActorGender.MALE, raw={"javdb": {"name": "x"}}),
        Actor(name="男有锁", gender=ActorGender.MALE, raw={"javdb": {"name": "x"}}, locked_fields=["birthday"]),
        Actor(name="女有资料", gender=ActorGender.FEMALE, raw={"javdb": {"name": "x"}}),
        Actor(name="未知有资料", raw={"javdb": {"name": "x"}}),
    )
    async with repo._session() as session:
        flagged_id = _must((await session.exec(select(Actor).where(col(Actor.name) == "男被标记"))).one().id)
        aliased_id = _must((await session.exec(select(Actor).where(col(Actor.name) == "男有别名"))).one().id)
    await _add(
        repo, ActorPerformerFlag(actor_id=flagged_id, level="name_only"), ActorAlias(actor_id=aliased_id, name="x")
    )
    got = await _names(repo, FacetKind.ACTOR, keep_scraped=keep_scraped)
    assert got["items"] == items
    scan = await _actor_scan(repo, keep_scraped=keep_scraped)
    assert scan.protected["person_data"] == person_data
    assert scan.protected["performer_flag"] == 1  # 男被标记 (只撞名的标记也保护男演员)
    assert scan.protected["locked_fields"] == 1


@pytest.mark.parametrize(
    ("field_sources", "orphan"),
    [
        pytest.param({"gender": "film_cast"}, True, id="只记了影片名单推断的性别: 不算人物资料"),
        pytest.param({"gender": "minnano"}, True, id="只有性别来源一项: 不算 (资料站证实时另有 raw / provider_ids)"),
        pytest.param({"gender": "film_cast", "birthday": "minnano"}, False, id="还有别的资料项来源: 算"),
        pytest.param({}, True, id="空"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_gender_only_field_source_is_not_person_data(
    repo: Repository, field_sources: dict[str, str], orphan: bool
) -> None:
    """N・Yさん 的形状: 影片名单里出现过、性别按名单推断记了 film_cast, 之后名单把它清掉了; 没有别的资料, 应当随影片清掉."""
    await _add(repo, Actor(name="N・Yさん", field_sources=field_sources))
    got = await _names(repo, FacetKind.ACTOR, keep_scraped=True)  # 什么算人物资料只在局部清理口径下有区别
    assert (got["items"] == ["N・Yさん"]) is orphan
    assert ("person_data" in got["protected"]) is not orphan
    assert (await _names(repo, FacetKind.ACTOR))["items"] == ["N・Yさん"]  # 整类清理都清


@pytest.mark.parametrize(
    ("touch", "given_kept", "full_kept", "full_kept_bulk"),
    [
        pytest.param("raw", False, True, False, id="按名字搜来的站点快照: 只写名不保留, 全名仅局部清理保留"),
        pytest.param("image", False, True, False, id="头像地址: 同上"),
        pytest.param("alias", False, True, False, id="刮削写入的别名行: 同上"),
        pytest.param("flag_name_only", False, True, False, id="只撞名的变性标记: 同上"),
        pytest.param("flag_confirmed", True, True, True, id="有硬证据的变性标记: 都保留"),
        pytest.param("review_pending", False, False, False, id="程序生成的待审: 都不保留"),
        pytest.param("review_auto", False, True, False, id="自动合并记录: 只在局部清理时保留全名"),
        pytest.param("review_withdrawn", False, False, False, id="重审撤回的记录: 都不保留"),
        pytest.param("review_rejected", True, True, True, id="用户判过不是同一个: 都保留"),
        pytest.param("review_merged", True, True, True, id="用户确认合并: 都保留"),
        pytest.param("locked", True, True, True, id="锁定字段: 都保留"),
        pytest.param("rule", True, True, True, id="分类规则: 都保留"),
        pytest.param("none", False, False, False, id="什么都没有: 都清"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_given_name_only_actor_is_kept_only_by_user_actions(
    repo: Repository, touch: str, given_kept: bool, full_kept: bool, full_kept_bulk: bool
) -> None:
    """(fork) 只写名的短假名演员 (りか): 换成全名后没有影片, 按名字搜来的资料 / 别名 / 撞名标记 / 程序生成的查重记录都不保留它;
    用户自己的动作照常保留. 全名演员 (逢見リカ) 在影片写入时的局部清理里仍按资料保留, 整类清理 (用户 12-21) 不再按刮削写入的资料与程序自动合并的记录保留."""
    statuses = {
        "review_pending": FacetDedupStatus.PENDING,
        "review_auto": FacetDedupStatus.AUTO_MERGED,
        "review_withdrawn": FacetDedupStatus.WITHDRAWN,
        "review_rejected": FacetDedupStatus.REJECTED,
        "review_merged": FacetDedupStatus.MERGED,
    }
    for name in ("りか", "逢見リカ"):
        actor = Actor(
            name=name,
            raw={"minnano": {"name": "三島奈津子"}} if touch == "raw" else {},
            image_urls=["http://x/a.jpg"] if touch == "image" else [],
            locked_fields=["birthday"] if touch == "locked" else [],
        )
        await _add(repo, actor)
        actor_id = _must(actor.id)
        if touch == "alias":
            await _add(repo, ActorAlias(actor_id=actor_id, name=f"{name}別名"))
        if touch.startswith("flag_"):
            await _add(repo, ActorPerformerFlag(actor_id=actor_id, level=touch.removeprefix("flag_")))
        if touch in statuses:
            await _add(
                repo,
                FacetDedupReview(
                    kind=FacetKind.ACTOR,
                    names=["別の人", name],
                    source=FacetDedupSource.SOUGOUWIKI,
                    status=statuses[touch],
                ),
            )
        if touch == "rule":
            await _add(
                repo, FacetRule(kind=FacetKind.ACTOR, source_name=name, action=FacetRuleAction.ALIAS, target_name="x")
            )
    orphans = (await _names(repo, FacetKind.ACTOR, keep_scraped=True))["items"]
    assert ("りか" not in orphans) is given_kept
    assert ("逢見リカ" not in orphans) is full_kept
    bulk = (await _names(repo, FacetKind.ACTOR))["items"]
    assert ("りか" not in bulk) is given_kept
    assert ("逢見リカ" not in bulk) is full_kept_bulk


@pytest.mark.parametrize(
    ("status", "protected"),
    [
        # 查重自动生成、还没人判过的待审与撤回的记录不算用户动过
        (FacetDedupStatus.PENDING, False),
        (FacetDedupStatus.WITHDRAWN, False),
        # 判过 / 执行过的照旧保护
        (FacetDedupStatus.REJECTED, True),
        (FacetDedupStatus.MERGED, True),
        (FacetDedupStatus.AUTO_MERGED, True),
        (FacetDedupStatus.UNDONE, True),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_only_judged_dedup_reviews_protect(repo: Repository, status: FacetDedupStatus, protected: bool) -> None:
    await _add(
        repo,
        Series(name="B"),
        FacetDedupReview(
            kind=FacetKind.SERIES,
            names=["B"],
            counts={"B": 0},
            reason="名字过短",
            source=FacetDedupSource.RULE,
            status=status,
        ),
    )
    got = await _names(repo, FacetKind.SERIES)
    assert got == (
        {"items": [], "protected": ["facet_dedup_review"]} if protected else {"items": ["B"], "protected": []}
    )


# (fork) 用户 12-27: 整类清理时, 资料齐全且刮完的非男演员保留; 缺头像或缺资料的照旧清; 还在刮的不判.
_COMPLETE: dict[str, Any] = {
    "image_urls": ["http://x/a.jpg"],
    "birthday": "1990-05-06",
    "last_scraped_at": datetime(2026, 12, 20, tzinfo=UTC),
}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        pytest.param({}, "complete_profile", id="头像+生日+刮过: 保留"),
        pytest.param({"birthday": None, "height": 160}, "complete_profile", id="没有生日但有身高: 保留"),
        pytest.param({"image_urls": []}, None, id="缺头像: 清"),
        pytest.param({"image_urls": ["http://x/now_printing/a.jpg"]}, None, id="头像只有占位图: 清"),
        pytest.param({"birthday": None, "overview": "简介"}, None, id="只有简介, 缺生日和身材: 清"),
        pytest.param({"last_scraped_at": None}, None, id="没刮过、也没有刮削任务: 清"),
        pytest.param({"locked_fields": ["birthday"], "image_urls": []}, "locked_fields", id="缺头像但手动改过: 保留"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_keeps_actors_with_complete_profile(
    repo: Repository, changes: dict[str, Any], reason: str | None
) -> None:
    await _add(repo, Actor(name="逢見リカ", gender=ActorGender.FEMALE, **{**_COMPLETE, **changes}))
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ([] if reason else ["逢見リカ"])
    assert scan.protected == ({reason: 1} if reason else {})


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        pytest.param({}, None, id="按名字搜来的齐全资料: 清"),
        pytest.param({"locked_fields": ["birthday"]}, "locked_fields", id="手动改过锁定: 保留"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_ignores_searched_profile_of_given_name_only_actor(
    repo: Repository, changes: dict[str, Any], reason: str | None
) -> None:
    """只写名的短假名演员: 按名字搜来的资料多是别人的, 不能当「资料齐全」(用户 12-27)."""
    await _add(repo, Actor(name="りか", gender=ActorGender.FEMALE, **{**_COMPLETE, **changes}))
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ([] if reason else ["りか"])
    assert scan.protected == ({reason: 1} if reason else {})


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.RUNNING])
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_leaves_actors_still_being_scraped(repo: Repository, status: TaskStatus) -> None:
    await _add(repo, Actor(id=7, name="还在刮"), Actor(id=8, name="没有任务"))
    task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == task.id).values(status=status))
        await session.commit()
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ["没有任务"]
    assert scan.protected == {"scrape_pending": 1}


@pytest.mark.parametrize("status", [TaskStatus.DONE, TaskStatus.FAILED])
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_ignores_finished_scrape_tasks(repo: Repository, status: TaskStatus) -> None:
    await _add(repo, Actor(id=7, name="刮过了"))
    task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == task.id).values(status=status))
        await session.commit()
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ["刮过了"]


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_scrape_does_not_keep_male_actor(repo: Repository) -> None:
    await _add(repo, Actor(id=7, name="男演员", gender=ActorGender.MALE))
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ["男演员"]


def _failed(reason: str) -> dict[str, Any]:
    return {"minnano": {"_stale": {"reason": reason}}}


@pytest.mark.parametrize(
    ("raw", "retries", "kept"),
    [
        pytest.param(_failed("timeout"), None, True, id="请求失败、还没排过重试: 保留"),
        pytest.param(_failed("timeout"), 2, True, id="重试次数没用完: 保留"),
        pytest.param(_failed("timeout"), 3, False, id="重试次数用完: 清"),
        pytest.param(_failed("not_found"), None, False, id="查无此人不重试: 清"),
        pytest.param({}, 0, True, id="从没取到过的站等重试: 保留"),
        pytest.param({"minnano": {}}, 1, False, id="后来取到了, 重试行还没清掉: 清"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_waits_for_site_retries(
    repo: Repository, raw: dict[str, Any], retries: int | None, kept: bool
) -> None:
    await _add(repo, Actor(id=7, name="逢見リカ", raw=raw))
    if retries is not None:
        await _add(repo, ActorSiteRetry(actor_id=7, site="minnano", retries=retries))
    scan = await _actor_scan(repo, keep_scraped=False)
    assert [i.name for i in scan.items] == ([] if kept else ["逢見リカ"])
    assert scan.protected == ({"scrape_pending": 1} if kept else {})


@pytest.mark.asyncio(loop_scope="function")
async def test_complete_profile_does_not_change_male_or_write_time_rules(repo: Repository) -> None:
    await _add(repo, Actor(name="男资料全", gender=ActorGender.MALE, **_COMPLETE), Actor(name="女资料全", **_COMPLETE))
    assert (await _names(repo, FacetKind.ACTOR))["items"] == ["男资料全"]
    kept = await _actor_scan(repo, keep_scraped=True)  # 局部清理口径不变: 男演员清, 女演员按人物资料保留
    assert [i.name for i in kept.items] == ["男资料全"]
    assert kept.protected == {"person_data": 1}


async def _reviews(repo: Repository) -> dict[str, tuple[FacetDedupStatus, str]]:
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview))).all()
    return {"、".join(row.names): (row.status, row.reason) for row in rows}


def _review(
    names: list[str], status: FacetDedupStatus = FacetDedupStatus.PENDING, kind: FacetKind = FacetKind.SERIES
) -> FacetDedupReview:
    return FacetDedupReview(
        kind=kind, names=names, counts={}, reason="原理由", source=FacetDedupSource.RULE, status=status
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_orphans_withdraws_pending_reviews_that_name_them(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-010", series="在用系列")
    await _add(
        repo,
        Series(name="B"),
        _review(["B"]),
        _review(["B", "在用系列"]),
        _review(["在用系列", "别的系列"]),  # 不涉及删掉的名字
        _review(["B"], kind=FacetKind.STUDIO),  # 别的种类同名
    )

    scans = {scan.kind: scan for scan in await repo.delete_orphan_facets([FacetKind.SERIES])}

    assert [i.name for i in scans[FacetKind.SERIES].items] == ["B"]
    async with repo._session() as session:
        rows = (await session.exec(select(FacetDedupReview).order_by(col(FacetDedupReview.id)))).all()
    got = [(row.kind, row.names, row.status, row.reason.split(" | ")[0], row.decided_at is not None) for row in rows]
    assert got == [
        (FacetKind.SERIES, ["B"], FacetDedupStatus.WITHDRAWN, "条目已没有影片, 按空条目清掉: 「B」", True),
        (FacetKind.SERIES, ["B", "在用系列"], FacetDedupStatus.WITHDRAWN, "条目已没有影片, 按空条目清掉: 「B」", True),
        (FacetKind.SERIES, ["在用系列", "别的系列"], FacetDedupStatus.PENDING, "原理由", False),
        (FacetKind.STUDIO, ["B"], FacetDedupStatus.PENDING, "原理由", False),
    ]
    assert rows[0].reason.endswith(" | 原理由")


@pytest.mark.asyncio(loop_scope="function")
async def test_film_rewrite_prunes_series_held_only_by_a_pending_review(repo: Repository) -> None:
    """影片换掉系列后, 只被待审卡指着的旧系列照样清掉, 卡一起撤回."""
    await repo.upsert_metadata("AAA-011", series="B")
    await _add(repo, _review(["B"]))

    await repo.upsert_metadata("AAA-011", series="正式系列")

    async with repo._session() as session:
        assert [s.name for s in (await session.exec(select(Series))).all()] == ["正式系列"]
        (row,) = (await session.exec(select(FacetDedupReview))).all()
    assert row.status is FacetDedupStatus.WITHDRAWN


@pytest.mark.parametrize(
    ("status", "written_as", "protected"),
    [
        pytest.param(CostarStatus.PENDING, "展示名", True, id="待审共演写的是展示名: 保留"),
        pytest.param(CostarStatus.PENDING, "别名", True, id="待审共演里某来源写的是她的别名: 保留"),
        pytest.param(CostarStatus.PENDING, "全角", True, id="只差全半角 (比对键相同): 保留"),
        pytest.param(CostarStatus.REVOKED, "展示名", False, id="用户撤回的: 不保留"),
        pytest.param(CostarStatus.PENDING, "别人", False, id="待审的是别人: 不保留"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_actor_named_in_pending_costar_is_kept(
    repo: Repository, status: CostarStatus, written_as: str, protected: bool
) -> None:
    """(fork) 名字 (或别名) 在待审共演里的演员没有影片也不清: 采纳了她就回到影片上, 两种清理口径都一样."""
    meta = await repo.upsert_metadata("REAL-001", actors=["主演"])
    actor = Actor(name="月島ABC", gender=ActorGender.FEMALE, raw={"minnano": {"name": "月島ABC"}})
    await _add(repo, actor)
    await _add(repo, ActorAlias(actor_id=_must(actor.id), name="旧芸名"))
    written = {"展示名": "月島ABC", "别名": "旧芸名", "全角": "月島ＡＢＣ", "别人": "別の人"}[written_as]
    await _add(
        repo,
        CostarRecord(
            metadata_id=_must(meta.id),
            name="记录名" if written_as == "别名" else written,
            status=status,
            sources=["javdb"],
            groups=["javdb"],
            written={"javdb": written},
        ),
    )
    for keep_scraped in (False, True):
        scan = await _actor_scan(repo, keep_scraped=keep_scraped)
        assert ("月島ABC" not in [i.name for i in scan.items]) is (protected or keep_scraped)
        assert ("pending_costar" in scan.protected) is protected


@pytest.mark.asyncio(loop_scope="function")
async def test_alias_that_is_another_actors_display_name_is_not_a_reference(repo: Repository) -> None:
    """(fork) 影片名单里的「カナ」挂的是以它为展示名的那位; 别名里也有「カナ」的另一位不因此算被引用 (かな #3164 型)."""
    await repo.upsert_metadata("AAA-004", actors=["カナ"])
    await _add(repo, Actor(name="かな"))
    shell = (await repo.get_actors_by_names(["かな"]))[0]
    await _add(repo, ActorAlias(actor_id=_must(shell.id), name="カナ"))
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR]))[0]
    assert [item.name for item in scan.items] == ["かな"]


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_generated_rule_names_do_not_protect_empty_entities(repo: Repository) -> None:
    """(12-21 审计 P4) r18dev 同步自动生成的规则不是「用户动过」: 它的目标名 / 来源名没有影片时可清; 手动规则照旧保护."""
    from amane.db.models import FacetRuleOrigin

    await _add(
        repo,
        Studio(name="自动目标"),
        Studio(name="自动来源"),
        Studio(name="手动目标"),
        FacetRule(
            kind=FacetKind.STUDIO,
            source_name="自动来源",
            action=FacetRuleAction.ALIAS,
            target_name="自动目标",
            origin=FacetRuleOrigin.R18DEV,
        ),
        FacetRule(
            kind=FacetKind.STUDIO,
            source_name="手动来源",
            action=FacetRuleAction.ALIAS,
            target_name="手动目标",
            origin=FacetRuleOrigin.MANUAL,
        ),
    )
    got = await _names(repo, FacetKind.STUDIO)
    assert got["items"] == ["自动来源", "自动目标"]
    assert got["protected"] == ["facet_rule"]


@pytest.mark.asyncio(loop_scope="function")
async def test_replacing_costar_records_releases_actors_only_held_by_the_old_pending_rows(repo: Repository) -> None:
    """(fork) 影片名单换掉旧名字时, 待审共演行还挡着它们 (括号被拆坏的写法); 整组替换掉待审行后, 没有别的依据的空条目随之清掉, 其余不动."""
    meta = await repo.upsert_metadata("REAL-001", actors=["主演"])
    broken = Actor(name="晶エリー（新井エリー", gender=ActorGender.FEMALE, field_sources={"gender": "film_cast"})
    kept = Actor(name="别的人", gender=ActorGender.FEMALE, field_sources={"gender": "film_cast"})
    await _add(repo, broken, kept)
    await _add(
        repo,
        CostarRecord(
            metadata_id=_must(meta.id),
            name="晶エリー（新井エリー",
            status=CostarStatus.PENDING,
            sources=["dmm"],
            groups=["dmm"],
            written={"dmm": "晶エリー（新井エリー"},
        ),
    )
    assert "pending_costar" in (await _actor_scan(repo, keep_scraped=True)).protected
    await repo.replace_costar_records(_must(meta.id), [])
    async with repo._session() as session:
        names = {a.name for a in (await session.exec(select(Actor))).all()}
    assert "晶エリー（新井エリー" not in names
    assert "别的人" in names  # 不在被替换的待审行里: 不扫


@pytest.mark.asyncio(loop_scope="function")
async def test_replacing_costar_records_keeps_actors_with_a_reason_to_stay(repo: Repository) -> None:
    """整组替换后的局部清理只删没有任何依据的空条目: 锁定、挂了用户标签、有刮削资料的女演员、以及这次新名单里同名加回的都不动."""
    meta = await repo.upsert_metadata("REAL-002", actors=["主演"])
    ut, _ = await repo.ensure_user_tags(["我的标签"])
    assert ut[0].id is not None
    names = ["空壳甲（乙", "锁定甲（乙", "标签甲（乙", "资料甲（乙", "加回甲（乙"]
    await _add(
        repo,
        Actor(name=names[0], gender=ActorGender.FEMALE, field_sources={"gender": "film_cast"}),
        Actor(name=names[1], gender=ActorGender.FEMALE, locked_fields=["image_urls"]),
        Actor(name=names[2], gender=ActorGender.FEMALE),
        Actor(name=names[3], gender=ActorGender.FEMALE, raw={"javdb": {"name": "x"}}),
        Actor(name=names[4], gender=ActorGender.FEMALE, field_sources={"gender": "film_cast"}),
    )
    tagged = (await repo.get_actors_by_names([names[2]]))[0]
    await _add(repo, ActorUserTag(actor_id=_must(tagged.id), user_tag_id=ut[0].id))
    await _add(
        repo,
        *(
            CostarRecord(
                metadata_id=_must(meta.id),
                name=name,
                status=CostarStatus.PENDING,
                sources=["dmm"],
                groups=["dmm"],
                written={"dmm": name},
            )
            for name in names
        ),
    )
    again = {"name": names[4], "status": "pending", "reason": "single_source", "sources": ["dmm"], "groups": ["dmm"]}
    await repo.replace_costar_records(_must(meta.id), [again])
    async with repo._session() as session:
        left = {a.name for a in (await session.exec(select(Actor))).all()}
    assert names[0] not in left
    assert set(names[1:]) <= left


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_and_restored_actors_are_reread_by_the_film_index(repo: Repository) -> None:
    """批量删除和撤销放回都不经 ORM: 按作品反查演员的内存索引要跟着变."""
    page = {"minnano": {"name": "孤演员", "film_numbers": ["ABC-001"]}}
    await _add(repo, Actor(name="孤演员", raw=page))
    assert await repo.films_listed_by_many(["abc001"], actors=1) == {"abc001"}
    async with repo._session() as session:
        row = await find_row(session, "actors", {"name": "孤演员"})
    assert row is not None
    await repo.delete_orphan_facets([FacetKind.ACTOR])
    assert await repo.films_listed_by_many(["abc001"], actors=1) == set()
    async with repo._write_session() as session:
        await insert_row(session, "actors", row)
        await session.commit()
    assert await repo.films_listed_by_many(["abc001"], actors=1) == {"abc001"}


@pytest.mark.asyncio(loop_scope="function")
async def test_film_index_keeps_changes_it_failed_to_read(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _add(repo, Actor(name="甲", raw={"minnano": {"film_numbers": ["ABC-001"]}}))
    assert await repo.films_listed_by_many(["abc001"], actors=1) == {"abc001"}
    await _add(repo, Actor(name="乙", raw={"minnano": {"film_numbers": ["ABC-001"]}}))
    with monkeypatch.context() as patch:

        async def broken(*_args: object) -> None:
            raise OSError("读不到")

        patch.setattr(ActorFilmIndex, "_load", broken)
        with pytest.raises(OSError, match="读不到"):
            await repo.films_listed_by_many(["abc001"], actors=2)
    assert await repo.films_listed_by_many(["abc001"], actors=2) == {"abc001"}


async def _orphan_records(repo: Repository) -> list[UndoRecord]:
    return list((await repo.list_undo_records(kind="orphan_cleanup"))[0])


@pytest.mark.asyncio(loop_scope="function")
async def test_film_rewrite_records_removed_actor_and_it_can_be_restored(repo: Repository) -> None:
    """台账 Q290: 重刮把名单里只写名的人换成全名, 随之清掉的旧条目要进修改记录、打日志, 并能放回."""
    await repo.upsert_metadata("SGA-139", actors=["わかな"])
    async with repo._session() as session:
        old_id = _must((await session.exec(select(Actor).where(col(Actor.name) == "わかな"))).one().id)

    with as_task(7), capture_logs() as logs:
        await repo.upsert_metadata("SGA-139", actors=["城山若菜"])

    assert await repo.get_actors_by_names(["わかな"]) == []
    [record] = await _orphan_records(repo)
    assert (record.title, record.entity, record.entity_id) == ("写 SGA-139 时清掉空条目: 演员 わかな", "actors", old_id)
    assert record.origin == "task:7"
    stored = await repo.get_undo_record(_must(record.id))
    assert stored is not None and stored[1] is not None  # 留档文件没有被丢掉
    [line] = [entry for entry in logs if entry["event"] == "empty entry removed"]
    assert (line["kind"], line["entity_id"], line["name"], line["number"]) == ("actor", old_id, "わかな", "SGA-139")

    result = await repo.restore_undo(_must(record.id))
    assert result is not None and not result.missing
    assert [a.name for a in await repo.get_actors_by_names(["わかな"])] == ["わかな"]


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_edit_records_removed_entries(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-020", series="旧系列", tags=["旧标签"])

    await repo.update_metadata(_must(meta.id), mode=WriteMode.MANUAL, series="新系列", tags=[])

    records = await _orphan_records(repo)
    assert sorted(r.title for r in records) == [
        "写 AAA-020 时清掉空条目: 标签 旧标签",
        "写 AAA-020 时清掉空条目: 系列 旧系列",
    ]
    assert {r.action for r in records} == {"prune_orphans"}
    for record in records:
        stored = await repo.get_undo_record(_must(record.id))
        assert stored is not None and stored[1] is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_replacing_costar_records_records_removed_actor_and_it_can_be_restored(repo: Repository) -> None:
    meta = await repo.upsert_metadata("SGA-140", title="t")
    await _add(repo, Actor(name="待审旧名"))
    entry = {"name": "待审旧名", "status": "pending", "reason": "single_source", "sources": ["dmm"], "groups": ["dmm"]}
    await repo.replace_costar_records(_must(meta.id), [entry])
    assert await _orphan_records(repo) == []

    with capture_logs() as logs:
        await repo.replace_costar_records(_must(meta.id), [])

    assert await repo.get_actors_by_names(["待审旧名"]) == []
    [record] = await _orphan_records(repo)
    assert record.title == "SGA-140 共演处置时清掉空条目: 演员 待审旧名"
    stored = await repo.get_undo_record(_must(record.id))
    assert stored is not None and stored[1] is not None
    assert [line["number"] for line in logs if line["event"] == "empty entry removed"] == ["SGA-140"]

    result = await repo.restore_undo(_must(record.id))
    assert result is not None and not result.missing
    assert [a.name for a in await repo.get_actors_by_names(["待审旧名"])] == ["待审旧名"]


@pytest.mark.asyncio(loop_scope="function")
async def test_name_sync_cleanup_records_removed_scalar_entities(repo: Repository) -> None:
    """台账 Q290 同类: 名字同步 / 撤回清掉的片商条目也进修改记录."""
    await _add(repo, Studio(name="旧牌子"), _review(["旧牌子", "别的"], kind=FacetKind.STUDIO))

    with as_task(8), capture_logs() as logs:
        assert await repo.delete_unused_scalar_entities(FacetKind.STUDIO, {"旧牌子"}) == ["旧牌子"]

    [record] = await _orphan_records(repo)
    assert (record.title, record.origin) == ("名字同步时清掉空条目: 片商 旧牌子", "task:8")
    assert (await _reviews(repo))["旧牌子、别的"][0] is FacetDedupStatus.PENDING  # 名字同步不动待审
    assert [line["name"] for line in logs if line["event"] == "empty entry removed"] == ["旧牌子"]
    result = await repo.restore_undo(_must(record.id))
    assert result is not None and not result.missing
    async with repo._session() as session:
        assert [s.name for s in (await session.exec(select(Studio))).all()] == ["旧牌子"]


@pytest.mark.asyncio(loop_scope="function")
async def test_tag_rewrites_record_removed_tags(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-030", tags=["改前标签"])
    await _add(repo, Tag(name="无片标签"), _review(["无片标签", "改前标签"], kind=FacetKind.TAG))

    await repo.set_film_tags(
        [MetadataFacetChange(metadata_id=_must(meta.id), before=["改后标签"], after=["改前标签"])], source="x"
    )
    assert await repo.delete_unlinked_tags(["无片标签", "改后标签"]) == 1

    records = await _orphan_records(repo)
    assert sorted(r.title for r in records) == [
        "改标签时清掉空条目: 标签 改前标签",
        "改标签时清掉空条目: 标签 无片标签",
    ]
    assert (await _reviews(repo))["无片标签、改前标签"][0] is FacetDedupStatus.PENDING  # 改标签不动待审
    for record in records:
        result = await repo.restore_undo(_must(record.id))
        assert result is not None and not result.missing
    async with repo._session() as session:
        names = sorted(t.name for t in (await session.exec(select(Tag))).all())
    assert names == sorted(["改前标签", "改后标签", "无片标签"])


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("failing_write", [1, 2], ids=["capture", "stage"])
async def test_archive_write_failure_skips_cleanup_and_keeps_the_film_write(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, failing_write: int
) -> None:
    """留档写不进: 这次不清条目 (没删就没有「删了没记录」), 影片照常写入."""
    meta = await repo.upsert_metadata("AAA-040", series="旧系列")
    await _add(repo, _review(["旧系列", "别的系列"]))
    real = capture.write_archive
    calls: list[Path] = []

    def write(directory: Path, name: str, body: dict[str, Any]) -> int:
        calls.append(directory / name)
        if len(calls) == failing_write:
            raise UndoWriteError("disk full")
        return real(directory, name, body)

    monkeypatch.setattr(capture, "write_archive", write)
    with capture_logs() as logs:
        await repo.upsert_metadata("AAA-040", series="新系列")

    stored = await repo.get_metadata(_must(meta.id))
    assert stored is not None and stored.series == "新系列"
    async with repo._session() as session:
        assert sorted(s.name for s in (await session.exec(select(Series))).all()) == sorted(["新系列", "旧系列"])
    assert await _orphan_records(repo) == []
    assert (await _reviews(repo))["旧系列、别的系列"] == (FacetDedupStatus.PENDING, "原理由")
    assert len(calls) == failing_write and not any(path.exists() for path in calls)
    events = [entry["event"] for entry in logs]
    assert "empty entry cleanup skipped, undo archive not written" in events
    assert "empty entry removed" not in events


@pytest.mark.asyncio(loop_scope="function")
async def test_restoring_a_cleanup_brings_the_withdrawn_review_back(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-041", series="旧系列")
    await _add(repo, _review(["旧系列", "别的系列"]))

    await repo.upsert_metadata("AAA-041", series="新系列")
    assert (await _reviews(repo))["旧系列、别的系列"][0] is FacetDedupStatus.WITHDRAWN

    [record] = await _orphan_records(repo)
    result = await repo.restore_undo(_must(record.id))
    assert result is not None and not result.missing
    assert (await _reviews(repo))["旧系列、别的系列"] == (FacetDedupStatus.PENDING, "原理由")


@pytest.mark.asyncio(loop_scope="function")
async def test_resolving_an_nfo_review_keeps_the_cleanup_record(repo: Repository) -> None:
    """``resolve_nfo_review`` 的事务由另一条记录提交, 清理记录的留档同样要保住."""
    meta = await repo.upsert_metadata("AAA-042", studio="旧牌子")
    await repo.replace_nfo_reviews(
        _must(meta.id),
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.STUDIO,
                status=NfoReviewStatus.PENDING,
                nfo_value="旧牌子",
                online_value="新牌子",
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=_must(meta.id))

    await repo.resolve_nfo_review(_must(rows[0].review.id), NfoReviewChoice.ONLINE, {"studio": "新牌子"})

    [record] = await _orphan_records(repo)
    assert record.title == "写 AAA-042 时清掉空条目: 片商 旧牌子"
    stored = await repo.get_undo_record(_must(record.id))
    assert stored is not None and stored[1] is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_large_cleanup_is_recorded_in_batches(repo: Repository) -> None:
    tags = [f"批量标签{i:03d}" for i in range(201)]
    meta = await repo.upsert_metadata("AAA-043", tags=tags)

    await repo.update_metadata(_must(meta.id), mode=WriteMode.MANUAL, tags=[])

    records = await _orphan_records(repo)
    assert len(records) == 2 and len({r.batch for r in records}) == 1 and records[0].batch
    for record in records:
        stored = await repo.get_undo_record(_must(record.id))
        assert stored is not None and stored[1] is not None
    await repo.restore_undo_batch(_must_str(records[0].batch))
    async with repo._session() as session:
        assert sorted(t.name for t in (await session.exec(select(Tag))).all()) == tags


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_is_dropped_when_the_outer_transaction_rolls_back(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理本身成功、外层随后出错回滚: 条目还在, 没打日志, 留档已删."""
    meta = await repo.upsert_metadata("AAA-044", series="旧系列")
    real = capture.write_archive
    written: list[Path] = []

    def write(directory: Path, name: str, body: dict[str, Any]) -> int:
        written.append(directory / name)
        return real(directory, name, body)

    async def fail_commit(_self: Staged) -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(capture, "write_archive", write)
    monkeypatch.setattr(Staged, "commit", fail_commit)
    with capture_logs() as logs, pytest.raises(RuntimeError):
        await repo.upsert_metadata("AAA-044", series="新系列")

    stored = await repo.get_metadata(_must(meta.id))
    assert stored is not None and stored.series == "旧系列"
    async with repo._session() as session:
        assert [s.name for s in (await session.exec(select(Series))).all()] == ["旧系列"]
    assert await _orphan_records(repo) == []
    assert written and not any(path.exists() for path in written)
    assert "empty entry removed" not in [entry["event"] for entry in logs]


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_actor_leaves_the_page_index_only_after_commit(repo: Repository) -> None:
    await _add(repo, Actor(name="わかな", provider_ids={"javdatabase": "wakana"}))
    ids = {"javdatabase": "wakana"}
    async with repo._session() as session:
        index = actor_page_index(session)
        [old_id] = await index.owners(session, MERGED, ids)

    async with repo._write_session() as session, staged(session) as records:
        await acquire_write_lock(session)
        [scan] = await scan_orphans(session, [FacetKind.ACTOR], keep_scraped_actors=True)
        assert await prune_recorded(session, [scan], records, context="测试清掉")
        assert old_id not in index._stale  # 保存点已释放, 事务还没提交
        await records.commit()

    assert old_id in index._stale
    async with repo._session() as session:
        assert await index.owners(session, MERGED, ids) == set()


@pytest.mark.parametrize(
    ("raw", "retries", "sites", "kept"),
    [
        pytest.param(
            _failed("timeout"), 1, RetrySites(profile=frozenset({"minnano"})), True, id="资料站还会重试: 保留"
        ),
        pytest.param(_failed("timeout"), 1, RetrySites(images=frozenset({"minnano"})), True, id="头像站还会重试: 保留"),
        pytest.param(_failed("timeout"), 1, RetrySites(), False, id="自动刮削关着或站点移出来源列表: 清"),
        pytest.param({}, 0, RetrySites(profile=frozenset({"minnano"})), True, id="从没取到过、资料站还会排: 保留"),
        pytest.param({}, 0, RetrySites(images=frozenset({"minnano"})), False, id="从没取到过的只排资料站: 清"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_bulk_cleanup_only_waits_for_sites_that_will_retry(
    repo: Repository, raw: dict[str, Any], retries: int, sites: RetrySites, kept: bool
) -> None:
    await _add(repo, Actor(id=7, name="逢見リカ", raw=raw))
    await _add(repo, ActorSiteRetry(actor_id=7, site="minnano", retries=retries))
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR], retry_sites=sites))[0]
    assert [i.name for i in scan.items] == ([] if kept else ["逢見リカ"])


def test_retrying_sites_follow_settings() -> None:
    hot = HotSettings()
    hot.actor_scraping.auto_scrape = True
    site = str(hot.actor_scraping.profile_sites[0])
    assert site in retrying_sites(hot).profile
    hot.actor_scraping.profile_sites = hot.actor_scraping.profile_sites[1:]
    assert site not in retrying_sites(hot).profile
    hot.actor_scraping.auto_scrape = False
    assert retrying_sites(hot) == RetrySites()
