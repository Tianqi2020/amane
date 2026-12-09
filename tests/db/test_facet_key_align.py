"""写库期按比对键归一: 片商 / 发行商 / 系列沿用库里已有的同键实体名; 演员名按展示名与别名的键唯命中解析."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.actor_lookup import resolve_actor_by_name
from amane.db.models import (
    Actor,
    ActorAlias,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    Publisher,
    Series,
    Studio,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

_MODELS = {FacetKind.STUDIO: Studio, FacetKind.PUBLISHER: Publisher, FacetKind.SERIES: Series}


async def _film(repo: Repository, number: str, kind: FacetKind, value: str) -> Metadata:
    match kind:
        case FacetKind.STUDIO:
            return await repo.upsert_metadata(number, studio=value)
        case FacetKind.PUBLISHER:
            return await repo.upsert_metadata(number, publisher=value)
        case FacetKind.SERIES:
            return await repo.upsert_metadata(number, series=value)
        case FacetKind.ACTOR:
            return await repo.upsert_metadata(number, actors=[value])
        case FacetKind.TAG:
            return await repo.upsert_metadata(number, tags=[value])
        case _:
            raise AssertionError(kind)


async def _seed(repo: Repository, kind: FacetKind, names_with_films: dict[str, int]) -> None:
    """直接写实体与影片 (绕过写库期归一), 造出同键多实体的存量."""
    async with repo._write_session() as session:
        serial = 0
        for name, films in names_with_films.items():
            session.add(_MODELS[kind](name=name))
            for _ in range(films):
                serial += 1
                session.add(Metadata.model_validate({"number": f"SEED-{serial}", str(kind): name}))
        await session.commit()


async def _entity_names(repo: Repository, kind: FacetKind) -> list[str]:
    async with repo._session() as session:
        return sorted((await session.exec(select(_MODELS[kind].name))).all())


@pytest.mark.parametrize("kind", [FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES])
@pytest.mark.parametrize(
    ("existing", "incoming", "stored"),
    [
        pytest.param({"SWITCH(SWITCH)": 1}, "SWITCH（SWITCH）", "SWITCH(SWITCH)", id="全角括号沿用已有"),
        pytest.param({"AVSCollector's": 1}, "AVS collector’s", "AVSCollector's", id="空白与撇号"),
        pytest.param({"S1 NO.1": 1}, "S1 NO.1", "S1 NO.1", id="同名原样"),
        pytest.param({"ワンズファクトリー": 1}, "ワンズファクトリ", "ワンズファクトリ", id="长音不同不归一"),
        pytest.param({}, "Brand New", "Brand New", id="没有同键实体"),
        pytest.param({"Foo Bar": 1, "FooBar": 3}, "foo-bar", "FooBar", id="多个同键取影片最多"),
        pytest.param({"Foo Bar": 2, "FooBar": 2}, "foo-bar", "Foo Bar", id="打平取 id 最小"),
        pytest.param({"FOO": 1, "foo": 0}, "foo", "foo", id="已有同名优先于同键"),
    ],
)
async def test_scalar_facet_aligns_to_existing_entity(
    repo: Repository, kind: FacetKind, existing: dict[str, int], incoming: str, stored: str
) -> None:
    await _seed(repo, kind, existing)
    meta = await _film(repo, "KEY-1", kind, incoming)
    assert meta.model_dump()[kind.value] == stored
    # 归一后不会新建只差写法的实体.
    assert set(await _entity_names(repo, kind)) == set(existing) | {stored}


async def test_alignment_applies_rule_to_chosen_name(repo: Repository) -> None:
    """沿用的实体名也要再过一遍规则: 它被登记为别名时落到规则目标."""
    await _seed(repo, FacetKind.STUDIO, {"Old Name": 1, "New Name": 1})
    async with repo._write_session() as session:
        session.add(
            FacetRule(
                kind=FacetKind.STUDIO, source_name="Old Name", action=FacetRuleAction.ALIAS, target_name="New Name"
            )
        )
        await session.commit()
    meta = await repo.upsert_metadata(number="KEY-2", studio="old-name")
    assert meta.studio == "New Name"


async def test_blocked_chosen_name_keeps_incoming_value(repo: Repository) -> None:
    await _seed(repo, FacetKind.STUDIO, {"Gone Studio": 1})
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.STUDIO, source_name="Gone Studio", action=FacetRuleAction.BLOCK))
        await session.commit()
    meta = await repo.upsert_metadata(number="KEY-3", studio="gone-studio")
    assert meta.studio == "gone-studio"


async def _actor(repo: Repository, name: str) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        return actor.id


async def _alias(repo: Repository, actor_id: int, name: str) -> None:
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=actor_id, name=name))
        await session.commit()


@pytest.mark.parametrize(
    ("name", "expect_existing"),
    [
        pytest.param("三上 悠亜", True, id="展示名只差空白"),
        pytest.param("みかみ ゆあ", True, id="别名只差空白"),
        pytest.param("三上悠亜", True, id="展示名精确"),
        pytest.param("三上悠亞", False, id="异体字不同键"),
    ],
)
async def test_actor_resolves_by_key(repo: Repository, name: str, expect_existing: bool) -> None:
    actor_id = await _actor(repo, "三上悠亜")
    await _alias(repo, actor_id, "みかみゆあ")
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, name, by_key=True)
        assert actor is not None
        assert (actor.id == actor_id) is expect_existing
        if not expect_existing:
            assert actor.name == name
        await session.commit()


async def test_actor_key_ambiguity_creates_new_entity(repo: Repository) -> None:
    """两个演员的展示名与别名同键时不猜, 以该名字本身新建."""
    first = await _actor(repo, "Yua Mikami")
    second = await _actor(repo, "Other")
    await _alias(repo, second, "yua-mikami")
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "yua mikami", by_key=True)
        assert actor is not None
        assert actor.id not in (first, second)
        assert actor.name == "yua mikami"
        await session.commit()


async def test_match_key_follows_rename_and_insert(repo: Repository) -> None:
    async with repo._write_session() as session:
        studio = Studio(name="Ａ B")
        session.add(studio)
        await session.flush()
        assert studio.match_key == "ab"
        studio.name = "C・D"
        session.add(studio)
        await session.commit()
        assert studio.match_key == "cd"


@pytest.mark.parametrize(
    ("existing", "incoming", "merged"),
    [
        pytest.param("AIKA", "Aika", False, id="纯拉丁字母不按键认成同一人"),
        pytest.param("Yua Mikami", "yua-mikami", False, id="纯拉丁字母带标点也不认"),
        pytest.param("三上悠亜 Yua", "三上悠亜Yua", True, id="含汉字照旧按键认"),
    ],
)
async def test_actor_key_resolution_skips_latin_only_names(
    repo: Repository, existing: str, incoming: str, merged: bool
) -> None:
    actor_id = await _actor(repo, existing)
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, incoming, by_key=True)
        assert actor is not None and (actor.id == actor_id) is merged
        await session.commit()


async def test_actor_key_resolution_is_off_by_default(repo: Repository) -> None:
    actor_id = await _actor(repo, "三上悠亜")
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "三上 悠亜")
        assert actor is not None and actor.id != actor_id
        await session.commit()


async def test_manual_writes_keep_what_the_user_typed(repo: Repository) -> None:
    """按键归一只在自动写入 (刮削) 做; 手动 PATCH 保留用户写的值."""
    from amane.db.repo_types import WriteMode

    await _seed(repo, FacetKind.STUDIO, {"Foo Bar": 3})
    await _actor(repo, "三上悠亜")
    scraped = await repo.upsert_metadata(number="KEY-9", studio="foo-bar", actors=["三上 悠亜"])
    assert scraped.studio == "Foo Bar" and scraped.actors == ["三上悠亜"]
    assert scraped.id is not None

    manual = await repo.update_metadata(scraped.id, mode=WriteMode.MANUAL, studio="foo-bar", actors=["三上 悠亜"])

    assert manual is not None and manual.studio == "foo-bar" and manual.actors == ["三上 悠亜"]


async def _seed_tags(repo: Repository, tags: dict[str, int]) -> None:
    """直接写标签实体与影片 (绕过写库期归一); 影片数 = 该标签关联行数."""
    from amane.db.models import MetadataTag, Tag

    async with repo._write_session() as session:
        serial = 0
        for name, films in tags.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata.model_validate({"number": f"TAG-{serial}", "tags": [name]})
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()


@pytest.mark.parametrize(
    ("existing", "incoming", "stored"),
    [
        pytest.param({"3P・4P": 1}, ["3P、4P"], ["3P・4P"], id="顿号归到中点写法"),
        pytest.param({"4时间以上作品": 1}, ["4時間以上作品"], ["4时间以上作品"], id="繁简归到已有"),
        pytest.param({"キャバ嬢・风俗嬢": 1}, ["キャバ嬢・風俗嬢"], ["キャバ嬢・风俗嬢"], id="日文混用繁简"),
        pytest.param({"3P・4P": 1}, ["3P・4P", "3P､4P"], ["3P・4P"], id="归一后去重保序"),
        pytest.param({"A B": 1, "AB": 3}, ["a-b", "Other"], ["AB", "Other"], id="多个同键取影片最多"),
        pytest.param({}, ["Brand New"], ["Brand New"], id="没有同键实体"),
        pytest.param({"ＶＲ": 5}, ["VR"], ["VR"], id="VR 固定写法不归并"),
        pytest.param({"ＶＲ": 5, "VR": 1}, ["ｖｒ"], ["ｖｒ"], id="VR 写法 (含全半角) 原样不归并"),
    ],
)
async def test_tags_align_to_existing_entities(
    repo: Repository, existing: dict[str, int], incoming: list[str], stored: list[str]
) -> None:
    await _seed_tags(repo, existing)
    meta = await repo.upsert_metadata("KEY-T", tags=incoming)
    assert meta.tags == stored


async def test_manual_tag_write_is_not_aligned(repo: Repository) -> None:
    from amane.db.repo_types import WriteMode

    await _seed_tags(repo, {"3P・4P": 2})
    meta = await repo.upsert_metadata("KEY-T2", tags=["x"])
    assert meta.id is not None
    manual = await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, tags=["3P、4P"])
    assert manual is not None and manual.tags == ["3P、4P"]


@pytest.mark.parametrize(
    ("existing", "incoming", "stored"),
    [
        pytest.param({"不倫": 5}, ["不伦"], ["不伦"], id="只有日文字形的旧实体: 保留中文新值"),
        pytest.param({"不倫": 5}, ["不倫"], ["不倫"], id="同名原样"),
        pytest.param({"不倫": 5, "不伦": 1}, ["不倫"], ["不倫"], id="库里已有同名实体优先于同键"),
        pytest.param({"不倫": 5}, ["時間停止"], ["時間停止"], id="没有同键实体原样"),
        pytest.param({"ＶＲ": 5, "VR": 1}, ["ｖｒ"], ["ｖｒ"], id="VR 写法原样不归并"),
        pytest.param({"3P・4P": 1}, ["3P、4P"], ["3P・4P"], id="拉丁标签照常归并"),
        pytest.param(
            {"キャバ嬢・風俗嬢": 1}, ["キャバ嬢･風俗嬢"], ["キャバ嬢･風俗嬢"], id="含假名的不算目标字形, 不归并"
        ),
    ],
)
async def test_chinese_target_only_aligns_tags_to_target_glyph_entities(
    repo: Repository, existing: dict[str, int], incoming: list[str], stored: list[str]
) -> None:
    from amane.enums import Language

    await _seed_tags(repo, existing)
    meta = await repo.upsert_metadata("KEY-G", tags=incoming, tag_glyph_target=Language.ZH_CN)
    assert meta.tags == stored


async def test_chinese_target_aligns_to_target_glyph_candidate_among_variants(repo: Repository) -> None:
    from amane.enums import Language

    # 同键里一个日文字形一个中文字形: 新写入的另一种写法 (全角空格差异) 只归到中文字形.
    await _seed_tags(repo, {"時間停止": 9, "时间停止": 1})
    meta = await repo.upsert_metadata("KEY-G2", tags=["時間 停止"], tag_glyph_target=Language.ZH_CN)
    assert meta.tags == ["时间停止"]
    without = await repo.upsert_metadata("KEY-G3", tags=["時間 停止"])
    assert without.tags == ["時間停止"]
