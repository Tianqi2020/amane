"""Q178: 这部片采纳过的「另一个人」在名单与关联行里的处理; 别的名字 (普通影片、规则改写) 照旧按展示名精确找或新建."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorAlias,
    CostarRecord,
    CostarStatus,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataActor,
)
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos.facet_helpers import sync_metadata_facets

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _actor(repo: Repository, name: str, aliases: Sequence[str] = ()) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(ActorAlias(actor_id=actor.id, name=alias) for alias in aliases)
        await session.commit()
        return actor.id


async def _adopt(
    repo: Repository,
    metadata_id: int,
    name: str,
    status: CostarStatus = CostarStatus.ADOPTED,
    reason: str | None = "approved",
) -> None:
    async with repo._write_session() as session:
        session.add(
            CostarRecord(metadata_id=metadata_id, name=name, status=status, reason=reason, sources=[], groups=[])
        )
        await session.commit()


async def _linked_names(repo: Repository, metadata_id: int) -> list[str]:
    async with repo._session() as session:
        rows = await session.exec(
            select(Actor.name)
            .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
            .where(col(MetadataActor.metadata_id) == metadata_id)
            .order_by(col(MetadataActor.position))
        )
        return list(rows.all())


async def _actor_names(repo: Repository) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(Actor.name))).all())


async def _scrape(repo: Repository, actors: list[str], adopted: Sequence[tuple[str, CostarStatus, str | None]]) -> int:
    """建片, 记采纳, 再按刮削 (自动写入, 按比对键归并) 写一次名单; 返回 metadata id."""
    meta = await repo.upsert_metadata("ADP-001")
    assert meta.id is not None
    for name, status, reason in adopted:
        await _adopt(repo, meta.id, name, status, reason)
    await repo.upsert_metadata("ADP-001", actors=actors)
    return meta.id


APPROVED = (CostarStatus.ADOPTED, "approved")


# --- clean_actor_names: 哪些采纳算数、什么时候保留原写法 ---


async def test_adopted_alias_spelling_stays_and_links_to_the_alias_owner(repo: Repository) -> None:
    """别名层 (M4): 采纳的写法只是 新名 的别名 (没有汉字假名, 比对键层不管), 照原写法留在名单里, 关联行挂 新名 一次, 不新建实体."""
    await _actor(repo, "新名", aliases=["OLDNAME"])
    metadata_id = await _scrape(repo, ["新名", "OLDNAME"], [("OLDNAME", *APPROVED)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名", "OLDNAME"]
    assert await _linked_names(repo, metadata_id) == ["新名"]
    assert "OLDNAME" not in await _actor_names(repo)


async def test_adopted_same_key_spelling_links_to_the_key_owner(repo: Repository) -> None:
    """比对键层 (M5): 采纳的写法与 三上悠亜 同比对键 (不是别名), 留在名单里, 关联行挂 三上悠亜, 不新建 ``三上 悠亜``."""
    await _actor(repo, "三上悠亜")
    metadata_id = await _scrape(repo, ["三上悠亜", "三上 悠亜"], [("三上 悠亜", *APPROVED)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["三上悠亜", "三上 悠亜"]
    assert await _linked_names(repo, metadata_id) == ["三上悠亜"]
    assert "三上 悠亜" not in await _actor_names(repo)


async def test_adopted_alias_alone_in_the_list_is_still_normalized(repo: Repository) -> None:
    """M2: 名单里没有别人也归到 新名 上时 (只此一个写法), 照常归并成展示名."""
    await _actor(repo, "新名", aliases=["OLDNAME"])
    metadata_id = await _scrape(repo, ["OLDNAME"], [("OLDNAME", *APPROVED)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名"]


async def test_machine_adopted_record_does_not_count(repo: Repository) -> None:
    """M9: 机器按规则补入的 ``ADOPTED`` (reason 为空) 不是用户的采纳, 照常归并去重."""
    await _actor(repo, "新名", aliases=["OLDNAME"])
    metadata_id = await _scrape(repo, ["新名", "OLDNAME"], [("OLDNAME", CostarStatus.ADOPTED, None)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名"]


async def test_adopted_then_source_gone_still_counts(repo: Repository) -> None:
    """M10: 采纳后来源已无 (``SOURCE_GONE``, reason approved) 仍是用户的采纳."""
    await _actor(repo, "新名", aliases=["OLDNAME"])
    metadata_id = await _scrape(repo, ["新名", "OLDNAME"], [("OLDNAME", CostarStatus.SOURCE_GONE, "approved")])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名", "OLDNAME"]
    assert await _linked_names(repo, metadata_id) == ["新名"]


async def test_adopted_record_with_bracket_alias_matches_like_is_adopted(repo: Repository) -> None:
    """L3: 采纳记录写成「甲（乙）」, 名单里是 乙: 与 ``conflict_rules.is_adopted`` 同一口径 (``costar_pieces``), 算采纳过."""
    from amane.handlers.conflict_rules import is_adopted

    assert is_adopted(["BETSUMEI（OLDNAME）"])("OLDNAME")
    await _actor(repo, "新名", aliases=["OLDNAME"])
    metadata_id = await _scrape(repo, ["新名", "OLDNAME"], [("BETSUMEI（OLDNAME）", *APPROVED)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名", "OLDNAME"]
    assert await _linked_names(repo, metadata_id) == ["新名"]


async def test_adopted_alias_of_a_blocked_actor_is_dropped(repo: Repository) -> None:
    """L2: 别名主人被屏蔽时, 采纳过的别名写法跟着去掉, 不保留原写法."""
    await _actor(repo, "新名", aliases=["OLDNAME", "OLDTWO"])
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.ACTOR, source_name="新名", action=FacetRuleAction.BLOCK))
        await session.commit()
    metadata_id = await _scrape(repo, ["OLDNAME", "OLDTWO"], [("OLDNAME", *APPROVED)])
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == []


# --- 关联行: 只有采纳的名字可按别名挂 ---


async def _raw_film(repo: Repository, actors: list[str], links: Sequence[int] = ()) -> int:
    """直接造影片 (绕过写库期归一), 关联行按 ``links`` 顺序."""
    async with repo._write_session() as session:
        meta = Metadata(number="RAW-001", actors=actors)
        session.add(meta)
        await session.flush()
        assert meta.id is not None
        session.add_all(
            MetadataActor(metadata_id=meta.id, actor_id=actor_id, position=i) for i, actor_id in enumerate(links)
        )
        await session.commit()
        return meta.id


async def _sync(repo: Repository, metadata_id: int) -> None:
    async with repo._write_session() as session:
        meta = await session.get(Metadata, metadata_id)
        assert meta is not None
        await sync_metadata_facets(session, meta)
        await session.commit()


@pytest.mark.parametrize(
    ("owner", "aliases", "written"),
    [("新名", ["旧名"], "旧名"), ("三上悠亜", [], "三上 悠亜")],
    ids=["alias", "same-key"],
)
async def test_plain_film_name_that_is_only_someone_elses_alias_gets_its_own_entity(
    repo: Repository, owner: str, aliases: list[str], written: str
) -> None:
    """M1: 普通影片 (没有采纳) 的真值名字没有同名实体、只是别人的别名或与别人同比对键, 照旧新建实体, 不挂到别人名下."""
    owner_id = await _actor(repo, owner, aliases=aliases)
    metadata_id = await _raw_film(repo, [written])
    await _sync(repo, metadata_id)
    assert await _linked_names(repo, metadata_id) == [written]
    assert [a.id for a in await repo.lookup_actors_by_name(owner)] == [owner_id]


async def test_rule_rewrite_to_someone_elses_alias_gets_its_own_entity(repo: Repository) -> None:
    """M1 (规则改写): 分类规则把名字改写成某演员的别名, 关联行挂到这个名字自己的实体上, 不挂到别名主人名下."""
    await _actor(repo, "新名", aliases=["旧名"])
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.ACTOR, source_name="改写前", action=FacetRuleAction.ALIAS, target_name="旧名")
        )
        await session.commit()
    meta = await repo.upsert_metadata("RULE-001", actors=["改写前"])
    assert meta.id is not None
    assert meta.actors == ["旧名"]
    assert await _linked_names(repo, meta.id) == ["旧名"]


async def test_adopted_name_with_a_shared_alias_gets_its_own_entity(repo: Repository) -> None:
    """M6: 采纳的写法是两个演员共用的别名 (不唯一), 不猜挂到哪一个上, 新建它自己的实体."""
    a = await _actor(repo, "甲", aliases=["旧名"])
    await _actor(repo, "乙", aliases=["旧名"])
    metadata_id = await _raw_film(repo, ["甲", "旧名"])
    await _adopt(repo, metadata_id, "旧名")
    await _sync(repo, metadata_id)
    assert await _linked_names(repo, metadata_id) == ["甲", "旧名"]
    assert [x.id for x in await repo.lookup_actors_by_name("甲")] == [a]


async def test_deleting_an_actor_does_not_count_its_aliases_for_adopted_names(repo: Repository) -> None:
    """M8: 删除 Y (它也有 旧名 这条别名) 时, 补齐关联行不算 Y 身上的别名: 采纳的 旧名 唯一归 新名, 不新建实体."""
    new_id = await _actor(repo, "新名", aliases=["旧名"])
    y_id = await _actor(repo, "Y", aliases=["旧名"])
    metadata_id = await _raw_film(repo, ["新名", "旧名", "Y"], links=[new_id, y_id])
    await _adopt(repo, metadata_id, "旧名")

    await repo.batch_delete_facets(FacetKind.ACTOR, [y_id])

    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.actors == ["新名", "旧名"]
    assert await _linked_names(repo, metadata_id) == ["新名"]
    assert "旧名" not in await _actor_names(repo)


# --- 撤销合并 / 改名重建: 采纳的写法不新建展示名实体 ---


async def test_undo_merge_keeps_adopted_spelling_on_the_restored_source_actor(repo: Repository) -> None:
    """M: 撤销合并时先建回源演员 (带别名), 再重建关联行; 采纳的 旧名 挂回源演员, 不新建展示名实体."""
    source_id = await _actor(repo, "源名", aliases=["OLDNAME"])
    await _actor(repo, "目标")
    metadata_id = await _raw_film(repo, ["源名", "OLDNAME"], links=[source_id])
    await _adopt(repo, metadata_id, "OLDNAME")
    draft = FacetGroupDraft(
        kind=FacetKind.ACTOR,
        names=["源名", "目标"],
        suggested_canonical="目标",
        confidence=0.9,
        reason="r",
        source=FacetDedupSource.KEY,
    )
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "目标", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    assert "源名" not in await _actor_names(repo)

    undone = await repo.undo_facet_group(merged.review.id)

    assert undone is not None and len(undone.restored) == 1
    assert "OLDNAME" not in await _actor_names(repo)
    assert await _linked_names(repo, metadata_id) == ["源名"]
    async with repo._session() as session:
        alias_owners = (
            await session.exec(select(Actor.name).join(ActorAlias).where(ActorAlias.name == "OLDNAME"))
        ).all()
    assert list(alias_owners) == ["源名"]


async def test_rename_rebuild_keeps_adopted_spelling_on_the_alias_owner(repo: Repository) -> None:
    """L-a: 演员改名后重建关联行时, 这部片采纳的写法仍挂在别名主人上, 不新建实体."""
    owner_id = await _actor(repo, "旧主", aliases=["OLDNAME"])
    # 名单里本就有新名: 改名不是原位改名, 关联行要按名单整体重建.
    metadata_id = await _raw_film(repo, ["旧主", "OLDNAME", "新主"], links=[owner_id])
    await _adopt(repo, metadata_id, "OLDNAME")

    assert await repo.rename_facet(FacetKind.ACTOR, owner_id, "新主") is not None

    assert "OLDNAME" not in await _actor_names(repo)
    assert await _linked_names(repo, metadata_id) == ["新主"]
