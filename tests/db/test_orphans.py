"""孤儿分类实体: 判定 (被引用 / 用户动过) 与删除."""

import pytest
from sqlalchemy import delete
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorAlias,
    ActorUserTag,
    Director,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    MetadataTag,
    Publisher,
    Series,
    SeriesCatalogLink,
    Studio,
    Tag,
    TaskType,
)
from amane.db.repository import Repository


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def _names(repo: Repository, kind: FacetKind) -> dict[str, list[str]]:
    scan = (await repo.find_orphan_facets([kind]))[0]
    return {"items": sorted(i.name for i in scan.items), "protected": sorted(scan.protected)}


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
    assert all(a.id is not None for a in actors.values())
    await _add(
        repo,
        ActorAlias(actor_id=actors["别名演员"].id, name="另一个名字"),
        ActorUserTag(actor_id=actors["挂标签演员"].id, user_tag_id=ut[0].id),
    )
    await repo.create_task(TaskType.ACTOR_PUSH, {"actor_ids": [actors["推送演员"].id], "force": False})
    got = await _names(repo, FacetKind.ACTOR)
    assert got["items"] == ["空白演员"]
    assert got["protected"] == ["actor_push", "aliases", "locked_fields", "user_tag"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_referenced_through_alias_is_kept(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-003", actors=["旧名"])
    await _add(repo, Actor(name="新名"))
    actor = (await repo.get_actors_by_names(["新名"]))[0]
    assert actor.id is not None
    await _add(repo, ActorAlias(actor_id=actor.id, name="旧名"))
    scan = (await repo.find_orphan_facets([FacetKind.ACTOR]))[0]
    assert scan.items == [] and scan.unreferenced == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_find_does_not_modify_and_delete_removes_dependents(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-004", tags=["在用"])
    await _add(repo, Tag(name="孤标签"), Series(name="孤系列"), Actor(name="孤演员"))
    series = (await repo.find_orphan_facets([FacetKind.SERIES]))[0].items[0]
    await _add(repo, SeriesCatalogLink(series_id=series.id, catalog_id=None, error="x"))

    await repo.find_orphan_facets()
    async with repo._session() as session:
        assert len((await session.exec(select(Tag))).all()) >= 2  # 查找不删

    deleted = await repo.delete_orphan_facets()
    assert deleted[FacetKind.TAG] == 1
    assert deleted[FacetKind.SERIES] == 1
    assert deleted[FacetKind.ACTOR] == 1
    async with repo._session() as session:
        assert [t.name for t in (await session.exec(select(Tag))).all()] == ["在用"]
        assert (await session.exec(select(SeriesCatalogLink))).all() == []
        assert (await session.exec(select(Actor).where(col(Actor.name) == "孤演员"))).all() == []
    # 再跑一遍没有可删的.
    assert all(count == 0 for count in (await repo.delete_orphan_facets()).values())
