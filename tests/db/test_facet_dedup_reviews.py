"""分类重名查重的库层: 实体清单、审核行、合并一组重名、撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorAlias,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    FacetRuleOrigin,
    Metadata,
    MetadataActor,
    Publisher,
    Series,
    Studio,
)
from amane.db.repo_types import FacetGroupDraft, UndoConflictError

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

SCALAR = [FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES]
_MODELS = {FacetKind.STUDIO: Studio, FacetKind.PUBLISHER: Publisher, FacetKind.SERIES: Series}


def _draft(kind: FacetKind, names: list[str], *, source: FacetDedupSource = FacetDedupSource.KEY) -> FacetGroupDraft:
    return FacetGroupDraft(
        kind=kind, names=names, suggested_canonical=names[0], confidence=0.9, reason="r", source=source
    )


async def _names(repo: Repository, kind: FacetKind) -> list[str]:
    async with repo._session() as session:
        model = Actor if kind == FacetKind.ACTOR else _MODELS[kind]
        return sorted((await session.exec(select(model.name))).all())


async def _films(repo: Repository, kind: FacetKind, spec: dict[str, list[str]]) -> dict[str, int]:
    """直接造影片与实体 (绕过写库期归一), 返回 番号 → metadata id."""
    ids: dict[str, int] = {}
    async with repo._write_session() as session:
        for name, numbers in spec.items():
            session.add(_MODELS[kind](name=name))
            for number in numbers:
                meta = Metadata.model_validate({"number": number, kind.value: name})
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                ids[number] = meta.id
        await session.commit()
    return ids


@pytest.mark.parametrize("kind", SCALAR)
async def test_entities_have_counts_and_prefixes(repo: Repository, kind: FacetKind) -> None:
    await _films(repo, kind, {"A": ["IPX-1", "IPX-2", "SSIS-3", "ABP-4", "ABP-5", "ABP-6", "MIDE-7"], "B": []})
    entities = {e.name: e for e in await repo.list_facet_dedup_entities(kind)}
    assert entities["A"].count == 7 and entities["B"].count == 0
    assert entities["A"].prefixes[:2] == ["ABP", "IPX"] and len(entities["A"].prefixes) == 3
    assert entities["B"].prefixes == []
    assert entities["A"].match_key == "a"


async def test_actor_entities_count_links(repo: Repository) -> None:
    await repo.upsert_metadata("ACT-1", actors=["甲", "乙"])
    await repo.upsert_metadata("ACT-2", actors=["甲"])
    entities = {e.name: e for e in await repo.list_facet_dedup_entities(FacetKind.ACTOR)}
    assert (entities["甲"].count, entities["乙"].count) == (2, 1)
    assert entities["甲"].prefixes == []


async def test_unsupported_kind_is_rejected(repo: Repository) -> None:
    with pytest.raises(ValueError, match="不支持"):
        await repo.list_facet_dedup_entities(FacetKind.USER_TAG)


@pytest.mark.parametrize("kind", SCALAR)
async def test_merge_into_existing_canonical_and_undo(repo: Repository, kind: FacetKind) -> None:
    ids = await _films(repo, kind, {"Foo Bar": ["M-1", "M-2"], "FooBar": ["M-3"], "Other": ["M-4"]})
    draft = _draft(kind, ["Foo Bar", "FooBar"])

    merged = await repo.merge_facet_group(
        kind, ["Foo Bar", "FooBar"], "Foo Bar", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )

    assert merged is not None
    row = merged.review
    assert (row.status, row.decided_canonical, row.counts) == (
        FacetDedupStatus.AUTO_MERGED,
        "Foo Bar",
        {"Foo Bar": 2, "FooBar": 1},
    )
    assert row.affected["sources"] == ["FooBar"] and row.decided_at is not None
    assert [c.metadata_id for c in merged.change.changes] == [ids["M-3"]]
    assert await _names(repo, kind) == ["Foo Bar", "Other"]
    meta = await repo.get_metadata(ids["M-3"])
    assert meta is not None and meta.model_dump()[kind.value] == "Foo Bar"
    async with repo._session() as session:
        rule = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "FooBar"))).one()
        assert rule.target_name == "Foo Bar"

    assert row.id is not None
    undone = await repo.undo_facet_group(row.id)

    assert undone is not None and undone.review.status is FacetDedupStatus.UNDONE
    assert [c.metadata_id for c in undone.restored] == [ids["M-3"]] and undone.skipped == 0
    meta = await repo.get_metadata(ids["M-3"])
    assert meta is not None and meta.model_dump()[kind.value] == "FooBar"
    assert await _names(repo, kind) == ["Foo Bar", "FooBar", "Other"]
    async with repo._session() as session:
        assert (await session.exec(select(FacetRule))).all() == []
    with pytest.raises(ValueError, match="已合并"):
        await repo.undo_facet_group(row.id)


@pytest.mark.parametrize("kind", SCALAR)
async def test_merge_into_new_name_renames_the_largest(repo: Repository, kind: FacetKind) -> None:
    ids = await _films(repo, kind, {"Foo Bar": ["M-1"], "FooBar": ["M-2", "M-3"]})

    merged = await repo.merge_facet_group(
        kind, ["Foo Bar", "FooBar"], "Foo-Bar", review=(_draft(kind, ["Foo Bar", "FooBar"]), FacetDedupStatus.MERGED)
    )

    assert merged is not None
    assert await _names(repo, kind) == ["Foo-Bar"]
    assert merged.review.affected["renamed_from"] == "FooBar" and sorted(merged.review.affected["sources"]) == [
        "Foo Bar",
        "FooBar",
    ]
    assert sorted(c.metadata_id for c in merged.change.changes) == sorted(ids.values())
    assert [(r.old, r.new) for r in merged.change.renames] == [("FooBar", "Foo-Bar"), ("Foo Bar", "Foo-Bar")]
    for number in ids:
        meta = await repo.get_metadata(ids[number])
        assert meta is not None and meta.model_dump()[kind.value] == "Foo-Bar"

    assert merged.review.id is not None
    await repo.undo_facet_group(merged.review.id)
    assert await _names(repo, kind) == ["Foo Bar", "FooBar"]
    for number, expected in {"M-1": "Foo Bar", "M-2": "FooBar", "M-3": "FooBar"}.items():
        meta = await repo.get_metadata(ids[number])
        assert meta is not None and meta.model_dump()[kind.value] == expected
    async with repo._session() as session:
        assert (await session.exec(select(FacetRule))).all() == []


async def test_undo_skips_films_changed_since(repo: Repository) -> None:
    ids = await _films(repo, FacetKind.STUDIO, {"Foo Bar": ["M-1"], "FooBar": ["M-2", "M-3"]})
    merged = await repo.merge_facet_group(
        FacetKind.STUDIO,
        ["Foo Bar", "FooBar"],
        "FooBar",
        review=(_draft(FacetKind.STUDIO, ["Foo Bar", "FooBar"]), FacetDedupStatus.AUTO_MERGED),
    )
    assert merged is not None and merged.review.id is not None
    await repo.update_metadata(ids["M-1"], studio="Something Else")

    undone = await repo.undo_facet_group(merged.review.id)

    assert undone is not None and (len(undone.restored), undone.skipped) == (0, 1)
    meta = await repo.get_metadata(ids["M-1"])
    assert meta is not None and meta.studio == "Something Else"


async def test_stale_group_writes_nothing(repo: Repository) -> None:
    await _films(repo, FacetKind.STUDIO, {"Only One": ["M-1"]})
    draft = _draft(FacetKind.STUDIO, ["Only One", "Gone"])

    assert (
        await repo.merge_facet_group(
            FacetKind.STUDIO, ["Only One", "Gone"], "Only One", review=(draft, FacetDedupStatus.AUTO_MERGED)
        )
        is None
    )
    assert (
        await repo.merge_facet_group(
            FacetKind.STUDIO, ["Only One", "Gone"], "New Name", review=(draft, FacetDedupStatus.AUTO_MERGED)
        )
        is None
    )
    assert await repo.merge_facet_group(FacetKind.STUDIO, ["A", "B"], "A", review=999) is None
    assert (await repo.list_facet_dedup_reviews())[1] == 0


async def test_merge_a_pending_review_by_id(repo: Repository) -> None:
    await _films(repo, FacetKind.SERIES, {"S 1": ["M-1"], "S1": ["M-2"]})
    [pending] = await repo.replace_pending_facet_dedup(
        FacetKind.SERIES, [(_draft(FacetKind.SERIES, ["S 1", "S1"], source=FacetDedupSource.LLM), {"S 1": 1, "S1": 1})]
    )
    assert pending.id is not None and pending.status is FacetDedupStatus.PENDING

    merged = await repo.merge_facet_group(FacetKind.SERIES, pending.names, "S1", review=pending.id)

    assert merged is not None and merged.review.id == pending.id
    assert merged.review.status is FacetDedupStatus.MERGED and merged.review.decided_canonical == "S1"
    assert merged.review.source is FacetDedupSource.LLM
    assert (await repo.list_facet_dedup_reviews())[1] == 1


async def test_actor_merge_and_undo(repo: Repository) -> None:
    """直接造数据绕过写库期归一, 模拟历史遗留的两个同键演员."""
    async with repo._write_session() as session:
        main, spaced = Actor(name="三上悠亜"), Actor(name="三上 悠亜")
        session.add_all([main, spaced])
        await session.flush()
        assert main.id is not None and spaced.id is not None
        both = Metadata(number="ACT-1", actors=["三上悠亜", "三上 悠亜"])
        only = Metadata(number="ACT-2", actors=["三上 悠亜"])
        session.add_all([both, only])
        await session.flush()
        assert both.id is not None and only.id is not None
        session.add_all(
            [
                MetadataActor(metadata_id=both.id, actor_id=main.id, position=0),
                MetadataActor(metadata_id=both.id, actor_id=spaced.id, position=1),
                MetadataActor(metadata_id=only.id, actor_id=spaced.id, position=0),
            ]
        )
        await session.commit()
        both_id, only_id = both.id, only.id
    draft = _draft(FacetKind.ACTOR, ["三上悠亜", "三上 悠亜"])

    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "三上悠亜", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )

    assert merged is not None and merged.review.id is not None
    assert await _names(repo, FacetKind.ACTOR) == ["三上悠亜"]
    async with repo._session() as session:
        assert (await session.exec(select(ActorAlias.name))).all() == ["三上 悠亜"]
    for metadata_id in (both_id, only_id):
        meta = await repo.get_metadata(metadata_id)
        assert meta is not None and meta.actors == ["三上悠亜"]

    undone = await repo.undo_facet_group(merged.review.id)

    assert undone is not None and (len(undone.restored), undone.skipped) == (2, 0)
    assert await _names(repo, FacetKind.ACTOR) == sorted(["三上悠亜", "三上 悠亜"])
    async with repo._session() as session:
        assert (await session.exec(select(ActorAlias.name))).all() == []
    both_meta, only_meta = await repo.get_metadata(both_id), await repo.get_metadata(only_id)
    assert both_meta is not None and both_meta.actors == ["三上悠亜", "三上 悠亜"]
    assert only_meta is not None and only_meta.actors == ["三上 悠亜"]
    # 关联行跟真值一致: 源名与目标同比对键, 撤销后仍挂回建回来的源演员, 不挂到合并目标上 (H1).
    restored = await _actor_ids(repo, ["三上悠亜", "三上 悠亜"])
    assert await _linked(repo, both_id) == [restored["三上悠亜"], restored["三上 悠亜"]]
    assert await _linked(repo, only_id) == [restored["三上 悠亜"]]


async def _actor_ids(repo: Repository, names: list[str]) -> dict[str, int]:
    async with repo._session() as session:
        rows = (await session.exec(select(Actor.name, Actor.id).where(col(Actor.name).in_(names)))).all()
        return {str(name): int(actor_id) for name, actor_id in rows if actor_id is not None}


async def _linked(repo: Repository, metadata_id: int) -> list[int]:
    async with repo._session() as session:
        rows = await session.exec(
            select(MetadataActor.actor_id)
            .where(col(MetadataActor.metadata_id) == metadata_id)
            .order_by(col(MetadataActor.position))
        )
        return [int(actor_id) for actor_id in rows.all()]


async def test_actor_merge_undo_relinks_a_source_whose_name_is_an_alias_of_the_target(repo: Repository) -> None:
    """H1: 源名早就是目标的别名 (撤销不删这条别名), 撤销后关联行挂回建回来的源演员, 不挂到合并目标上."""
    async with repo._write_session() as session:
        target, source = Actor(name="新艺名"), Actor(name="旧艺名")
        session.add_all([target, source])
        await session.flush()
        assert target.id is not None and source.id is not None
        session.add(ActorAlias(actor_id=target.id, name="旧艺名"))
        both = Metadata(number="ACT-1", actors=["新艺名", "旧艺名"])
        only = Metadata(number="ACT-2", actors=["旧艺名"])
        session.add_all([both, only])
        await session.flush()
        assert both.id is not None and only.id is not None
        session.add_all(
            [
                MetadataActor(metadata_id=both.id, actor_id=target.id, position=0),
                MetadataActor(metadata_id=both.id, actor_id=source.id, position=1),
                MetadataActor(metadata_id=only.id, actor_id=source.id, position=0),
            ]
        )
        await session.commit()
        both_id, only_id, target_id = both.id, only.id, target.id
    draft = _draft(FacetKind.ACTOR, ["新艺名", "旧艺名"])
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "新艺名", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    assert await _linked(repo, only_id) == [target_id]

    undone = await repo.undo_facet_group(merged.review.id)

    assert undone is not None and (len(undone.restored), undone.skipped) == (2, 0)
    restored = await _actor_ids(repo, ["新艺名", "旧艺名"])
    assert restored["新艺名"] == target_id and restored["旧艺名"] != target_id
    assert await _linked(repo, both_id) == [target_id, restored["旧艺名"]]
    assert await _linked(repo, only_id) == [restored["旧艺名"]]


async def test_reject_and_declined(repo: Repository) -> None:
    [pending, other] = await repo.replace_pending_facet_dedup(
        FacetKind.STUDIO,
        [
            (_draft(FacetKind.STUDIO, ["A", "B"]), {"A": 1, "B": 1}),
            (_draft(FacetKind.STUDIO, ["C", "D"]), {"C": 1, "D": 1}),
        ],
    )
    assert pending.id is not None and other.id is not None
    assert await repo.get_facet_dedup_review(pending.id) is not None

    rejected = await repo.reject_facet_dedup(pending.id)

    assert rejected is not None and rejected.status is FacetDedupStatus.REJECTED and rejected.decided_at is not None
    assert await repo.list_facet_dedup_declined(FacetKind.STUDIO) == [frozenset({"A", "B"})]
    assert await repo.list_facet_dedup_declined(FacetKind.SERIES) == []
    with pytest.raises(ValueError, match="已处理"):
        await repo.reject_facet_dedup(pending.id)
    assert await repo.reject_facet_dedup(999) is None

    # 重新查重: 待审整体替换, 已处理的保留.
    await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [])
    rows, total = await repo.list_facet_dedup_reviews()
    assert total == 1 and rows[0].id == pending.id
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING]))[1] == 0
    assert (await repo.list_facet_dedup_reviews(kind=FacetKind.SERIES))[1] == 0
    assert (await repo.list_facet_dedup_reviews(kind=FacetKind.STUDIO, statuses=[FacetDedupStatus.REJECTED]))[1] == 1


async def _two_actors(repo: Repository, source_aliases: list[str]) -> list[int]:
    async with repo._write_session() as session:
        main, spaced = Actor(name="三上悠亜"), Actor(name="三上 悠亜")
        session.add_all([main, spaced])
        await session.flush()
        assert main.id is not None and spaced.id is not None
        session.add_all(
            [ActorAlias(actor_id=main.id, name="Yua Mikami", position=0)]
            + [ActorAlias(actor_id=spaced.id, name=a, position=i) for i, a in enumerate(source_aliases)]
        )
        meta = Metadata(number="ACT-1", actors=["三上 悠亜"])
        session.add(meta)
        await session.flush()
        assert meta.id is not None
        session.add(MetadataActor(metadata_id=meta.id, actor_id=spaced.id, position=0))
        await session.commit()
        return [main.id, spaced.id]


async def test_actor_undo_returns_the_source_aliases(repo: Repository) -> None:
    await _two_actors(repo, ["ゆあ", "Aika"])
    draft = _draft(FacetKind.ACTOR, ["三上悠亜", "三上 悠亜"])
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "三上悠亜", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    async with repo._session() as session:
        assert sorted((await session.exec(select(ActorAlias.name))).all()) == sorted(
            ["Yua Mikami", "三上 悠亜", "ゆあ", "Aika"]
        )

    await repo.undo_facet_group(merged.review.id)

    async with repo._session() as session:
        rows = (await session.exec(select(Actor.name, ActorAlias.name).join(ActorAlias))).all()
    assert sorted(rows) == [("三上 悠亜", "Aika"), ("三上 悠亜", "ゆあ"), ("三上悠亜", "Yua Mikami")]


async def test_actor_without_films_is_rebuilt_with_its_aliases(repo: Repository) -> None:
    ids = await _two_actors(repo, ["ゆあ"])
    async with repo._write_session() as session:
        await session.exec(sqla_delete(MetadataActor))
        await session.commit()
    draft = _draft(FacetKind.ACTOR, ["三上悠亜", "三上 悠亜"])
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "三上悠亜", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None and ids

    await repo.undo_facet_group(merged.review.id)

    assert await _names(repo, FacetKind.ACTOR) == sorted(["三上悠亜", "三上 悠亜"])
    async with repo._session() as session:
        rows = (await session.exec(select(Actor.name, ActorAlias.name).join(ActorAlias))).all()
    assert ("三上 悠亜", "ゆあ") in rows


async def test_undo_restores_rewired_inbound_rules(repo: Repository) -> None:
    """合并时 ``X→B`` 被压成 ``X→A``; 撤销要还原成 ``X→B``."""
    await _films(repo, FacetKind.STUDIO, {"Foo Bar": ["M-1", "M-2"], "FooBar": ["M-3"]})
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.STUDIO, source_name="X", action=FacetRuleAction.ALIAS, target_name="FooBar")
        )
        await session.commit()
    draft = _draft(FacetKind.STUDIO, ["Foo Bar", "FooBar"])
    merged = await repo.merge_facet_group(
        FacetKind.STUDIO, draft.names, "Foo Bar", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    async with repo._session() as session:
        rules = {r.source_name: r.target_name for r in (await session.exec(select(FacetRule))).all()}
    assert rules == {"X": "Foo Bar", "FooBar": "Foo Bar"}

    await repo.undo_facet_group(merged.review.id)

    async with repo._session() as session:
        rules = {r.source_name: r.target_name for r in (await session.exec(select(FacetRule))).all()}
    assert rules == {"X": "FooBar"}


async def test_undo_refuses_when_rules_changed_since(repo: Repository) -> None:
    ids = await _films(repo, FacetKind.STUDIO, {"Foo Bar": ["M-1", "M-2"], "FooBar": ["M-3"]})
    draft = _draft(FacetKind.STUDIO, ["Foo Bar", "FooBar"])
    merged = await repo.merge_facet_group(
        FacetKind.STUDIO, draft.names, "Foo Bar", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    async with repo._write_session() as session:
        rule = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "FooBar"))).one()
        rule.target_name = "Elsewhere"
        session.add(rule)
        await session.commit()

    with pytest.raises(UndoConflictError, match="无法自动撤销"):
        await repo.undo_facet_group(merged.review.id)

    row = await repo.get_facet_dedup_review(merged.review.id)
    assert row is not None and row.status is FacetDedupStatus.AUTO_MERGED
    assert await _names(repo, FacetKind.STUDIO) == ["Foo Bar"]
    meta = await repo.get_metadata(ids["M-3"])
    assert meta is not None and meta.studio == "Foo Bar"


@pytest.mark.parametrize("kind", SCALAR)
async def test_undo_keeps_a_new_name_that_other_films_now_use(repo: Repository, kind: FacetKind) -> None:
    ids = await _films(repo, kind, {"Foo Bar": ["M-1"], "FooBar": ["M-2", "M-3"], "Elsewhere": ["M-4"]})
    merged = await repo.merge_facet_group(
        kind, ["Foo Bar", "FooBar"], "Brand New", review=(_draft(kind, ["Foo Bar", "FooBar"]), FacetDedupStatus.MERGED)
    )
    assert merged is not None and merged.review.id is not None
    match kind:
        case FacetKind.STUDIO:
            await repo.update_metadata(ids["M-4"], studio="Brand New")
        case FacetKind.PUBLISHER:
            await repo.update_metadata(ids["M-4"], publisher="Brand New")
        case _:
            await repo.update_metadata(ids["M-4"], series="Brand New")

    await repo.undo_facet_group(merged.review.id)

    # M-4 改用 Brand New 后 Elsewhere 没有影片了, 写入时已顺手删掉 (prune_dropped_facets).
    assert await _names(repo, kind) == sorted(["Brand New", "Foo Bar", "FooBar"])
    meta = await repo.get_metadata(ids["M-4"])
    assert meta is not None and meta.model_dump()[kind.value] == "Brand New"


async def test_merge_by_id_rechecks_pending_inside_the_lock(repo: Repository) -> None:
    await _films(repo, FacetKind.SERIES, {"S 1": ["M-1"], "S1": ["M-2"]})
    [pending] = await repo.replace_pending_facet_dedup(
        FacetKind.SERIES, [(_draft(FacetKind.SERIES, ["S 1", "S1"], source=FacetDedupSource.LLM), {"S 1": 1, "S1": 1})]
    )
    assert pending.id is not None
    await repo.reject_facet_dedup(pending.id)

    with pytest.raises(ValueError, match="已处理"):
        await repo.merge_facet_group(FacetKind.SERIES, pending.names, "S1", review=pending.id)
    assert await _names(repo, FacetKind.SERIES) == ["S 1", "S1"]


async def _tag_films(repo: Repository, spec: dict[str, list[str]]) -> dict[str, int]:
    from amane.db.models import MetadataTag, Tag

    ids: dict[str, int] = {}
    async with repo._write_session() as session:
        for name, numbers in spec.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for number in numbers:
                meta = Metadata(number=number, tags=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                ids[number] = meta.id
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()
    return ids


async def _tag_names(repo: Repository) -> list[str]:
    from amane.db.models import Tag

    async with repo._session() as session:
        return sorted((await session.exec(select(Tag.name))).all())


async def test_tag_merge_and_undo(repo: Repository) -> None:
    ids = await _tag_films(repo, {"3P・4P": ["M-1", "M-2"], "3P、4P": ["M-3"], "Other": ["M-4"]})
    entities = {e.name: e for e in await repo.list_facet_dedup_entities(FacetKind.TAG)}
    assert (entities["3P・4P"].count, entities["3P、4P"].count) == (2, 1)
    assert entities["3P・4P"].match_key == entities["3P、4P"].match_key
    draft = _draft(FacetKind.TAG, ["3P・4P", "3P、4P"])

    merged = await repo.merge_facet_group(
        FacetKind.TAG, draft.names, "3P・4P", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )

    assert merged is not None and merged.review.id is not None
    assert await _tag_names(repo) == ["3P・4P", "Other"]
    meta = await repo.get_metadata(ids["M-3"])
    assert meta is not None and meta.tags == ["3P・4P"]

    await repo.undo_facet_group(merged.review.id)

    assert await _tag_names(repo) == ["3P、4P", "3P・4P", "Other"]
    meta = await repo.get_metadata(ids["M-3"])
    assert meta is not None and meta.tags == ["3P、4P"]
    async with repo._session() as session:
        assert (await session.exec(select(FacetRule))).all() == []


async def test_tag_undo_keeps_a_new_name_other_films_now_use(repo: Repository) -> None:
    ids = await _tag_films(repo, {"A 1": ["M-1"], "A1": ["M-2", "M-3"], "Elsewhere": ["M-4"]})
    merged = await repo.merge_facet_group(
        FacetKind.TAG,
        ["A 1", "A1"],
        "Brand New",
        review=(_draft(FacetKind.TAG, ["A 1", "A1"]), FacetDedupStatus.MERGED),
    )
    assert merged is not None and merged.review.id is not None
    await repo.update_metadata(ids["M-4"], tags=["Brand New"])

    await repo.undo_facet_group(merged.review.id)

    # M-4 改用 Brand New 后 Elsewhere 没有影片了, 写入时已顺手删掉 (prune_dropped_facets).
    assert await _tag_names(repo) == ["A 1", "A1", "Brand New"]
    meta = await repo.get_metadata(ids["M-4"])
    assert meta is not None and meta.tags == ["Brand New"]


async def _rows(repo: Repository, model: type) -> list[dict[str, object]]:
    """整表逐列, 按 id 排 (撤销后要和合并前一样)."""
    async with repo._session() as session:
        found = (await session.exec(select(model))).all()
        return sorted((row.model_dump() for row in found), key=repr)


async def _favorite(repo: Repository, model: type, name: str) -> None:
    async with repo._write_session() as session:
        row = (await session.exec(select(model).where(col(model.name) == name))).one()
        row.is_favorite = True
        session.add(row)
        await session.commit()


@pytest.mark.parametrize("kind", SCALAR)
@pytest.mark.parametrize("canonical", ["Foo Bar", "Brand New"])
async def test_undo_brings_back_ids_and_favorites(repo: Repository, kind: FacetKind, canonical: str) -> None:
    """撤销后实体和合并前逐列一样: 编号、收藏都在, 目标上因合并带来的收藏收回."""
    await _films(repo, kind, {"Foo Bar": ["M-1"], "FooBar": ["M-3"]})
    await _favorite(repo, _MODELS[kind], "FooBar")
    before = await _rows(repo, _MODELS[kind])
    draft = _draft(kind, ["Foo Bar", "FooBar"])
    merged = await repo.merge_facet_group(kind, draft.names, canonical, review=(draft, FacetDedupStatus.AUTO_MERGED))
    assert merged is not None and merged.review.id is not None

    await repo.undo_facet_group(merged.review.id)

    assert await _rows(repo, _MODELS[kind]) == before


async def test_tag_undo_brings_back_favorite(repo: Repository) -> None:
    from amane.db.models import Tag

    await _tag_films(repo, {"3P・4P": ["M-1", "M-2"], "3P、4P": ["M-3"]})
    await _favorite(repo, Tag, "3P、4P")
    before = await _rows(repo, Tag)
    draft = _draft(FacetKind.TAG, ["3P・4P", "3P、4P"])
    merged = await repo.merge_facet_group(FacetKind.TAG, draft.names, "3P・4P", review=(draft, FacetDedupStatus.MERGED))
    assert merged is not None and merged.review.id is not None

    await repo.undo_facet_group(merged.review.id)

    assert await _rows(repo, Tag) == before


async def test_actor_undo_brings_back_user_tags_and_site_ids(repo: Repository) -> None:
    from amane.db.models import ActorSiteId, ActorUserTag, UserTag

    await repo.upsert_metadata("ACT-1", actors=["甲"])
    await repo.upsert_metadata("ACT-2", actors=["乙"])
    async with repo._write_session() as session:
        people = {a.name: a.id for a in (await session.exec(select(Actor))).all()}
        mine, theirs = UserTag(name="留下的"), UserTag(name="并掉的")
        session.add(mine)
        session.add(theirs)
        await session.flush()
        assert people["甲"] is not None and people["乙"] is not None and mine.id is not None and theirs.id is not None
        session.add(ActorUserTag(actor_id=people["甲"], user_tag_id=mine.id))
        session.add(ActorUserTag(actor_id=people["乙"], user_tag_id=theirs.id))
        session.add(ActorSiteId(actor_id=people["乙"], site="s", site_person_id="p1", name="乙"))
        await session.commit()
    before = [await _rows(repo, model) for model in (ActorUserTag, ActorSiteId)]
    draft = _draft(FacetKind.ACTOR, ["甲", "乙"])
    merged = await repo.merge_facet_group(FacetKind.ACTOR, draft.names, "甲", review=(draft, FacetDedupStatus.MERGED))
    assert merged is not None and merged.review.id is not None

    await repo.undo_facet_group(merged.review.id)

    after = [await _rows(repo, model) for model in (ActorUserTag, ActorSiteId)]
    for rows in (*before, *after):
        for row in rows:
            row.pop("id", None)
    assert after == before


@pytest.mark.parametrize("carried", [False, True])
@pytest.mark.parametrize("added", [False, True])
async def test_series_undo_takes_back_only_the_activation_of_the_merge(
    repo: Repository, added: bool, carried: bool
) -> None:
    """合并凑够两部才激活的, 撤销时收回; 合并后目标自己又添了片 (不靠这次合并也够两部) 的留着."""
    source = ["M-1", "M-4"] if carried else ["M-1"]  # 来源本来就激活着, 或两边各一部靠合并凑够
    await _films(repo, FacetKind.SERIES, {"S 1": source, "S1": ["M-2"]})
    [pending] = await repo.replace_pending_facet_dedup(
        FacetKind.SERIES,
        [(_draft(FacetKind.SERIES, ["S 1", "S1"], source=FacetDedupSource.LLM), {"S 1": len(source), "S1": 1})],
    )
    assert pending.id is not None
    merged = await repo.merge_facet_group(FacetKind.SERIES, pending.names, "S1", review=pending.id)
    assert merged is not None
    if added:
        await repo.upsert_metadata("M-3", series="S1")

    await repo.undo_facet_group(pending.id)

    async with repo._session() as session:
        stamps = {row.name: row.activated_at for row in (await session.exec(select(Series))).all()}
    assert (stamps["S1"] is not None) is added
    assert (stamps["S 1"] is not None) is carried


@pytest.mark.parametrize("target", ["Elsewhere", "Foo Bar"])
async def test_undo_restores_where_a_rule_came_from(repo: Repository, target: str) -> None:
    """被并名字自己原有一条自动规则: 撤销后仍是自动规则, 依据一并放回."""
    await _films(repo, FacetKind.STUDIO, {"Foo Bar": ["M-1", "M-2"], "FooBar": ["M-3"]})
    async with repo._write_session() as session:
        session.add(
            FacetRule(
                kind=FacetKind.STUDIO,
                source_name="FooBar",
                action=FacetRuleAction.ALIAS,
                target_name=target,
                origin=FacetRuleOrigin.R18DEV,
                evidence={"source": "r18dev"},
                source_key="maker:1",
            )
        )
        await session.commit()
    draft = _draft(FacetKind.STUDIO, ["Foo Bar", "FooBar"])
    merged = await repo.merge_facet_group(
        FacetKind.STUDIO, draft.names, "Foo Bar", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review is not None and merged.review.id is not None

    await repo.undo_facet_group(merged.review.id)

    async with repo._session() as session:
        rule = (await session.exec(select(FacetRule).where(col(FacetRule.source_name) == "FooBar"))).one()
    assert rule.target_name == target
    assert (rule.origin, rule.evidence, rule.source_key) == (FacetRuleOrigin.R18DEV, {"source": "r18dev"}, "maker:1")
