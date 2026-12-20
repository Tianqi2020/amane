"""查找名: 真名在前, 日文异体字写法在后; 只用于查询, 不写回演员名与别名."""

import pytest

from amane.db.actor_lookup import build_actor_lookup_names
from amane.db.models import Actor, ActorAlias
from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_lookup_names_append_variants_after_real_names(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="竹內真琴")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        names = await build_actor_lookup_names(session, actor)
    assert names[0] == "竹內真琴"
    assert "竹内真琴" in names
    assert len(names) == len(set(names))
    stored = await repo.get_actor(actor.id or 0)
    assert stored is not None and stored.name == "竹內真琴"
    assert await repo.get_actor_aliases(actor.id or 0) == []


@pytest.mark.asyncio
async def test_lookup_names_unchanged_for_plain_names(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="つぼみ")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        assert await build_actor_lookup_names(session, actor) == ["つぼみ"]


@pytest.mark.asyncio
async def test_variants_total_is_capped_per_actor(repo: Repository) -> None:
    from amane.utils.jp_variants import MAX_VARIANTS_PER_ACTOR

    aliases = ["澤田高嶋", "濱崎德國", "邊條內真", "國條島濱"]
    async with repo._write_session() as session:
        actor = Actor(name="竹內眞琴")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    await repo.save_actor(actor, aliases=aliases)
    async with repo._session() as session:
        names = await build_actor_lookup_names(session, actor)
    real = [actor.name, *aliases]
    assert names[: len(real)] == real
    assert len(names) - len(real) <= MAX_VARIANTS_PER_ACTOR
    assert len(names) == len(set(names))


@pytest.mark.parametrize(
    ("name", "aliases", "expected"),
    [
        pytest.param(
            "佐々木玲奈",
            ["旧名", "佐々木玲奈(2013)"],
            ["佐々木玲奈(2013)", "佐々木玲奈", "旧名"],
            id="去掉年份前的写法排最前",
        ),
        pytest.param("佐々木玲奈", ["別人(2013)"], ["佐々木玲奈", "別人(2013)"], id="括号外不是展示名的不提前"),
        pytest.param("佐々木玲奈(2013)", ["旧名"], ["佐々木玲奈(2013)", "旧名"], id="展示名带年份: 顺序不变"),
    ],
)
@pytest.mark.asyncio
async def test_year_marked_alias_of_the_display_name_is_tried_first(
    repo: Repository, name: str, aliases: list[str], expected: list[str]
) -> None:
    """展示名去掉年份后可能查到同名另一个人的页面: 带年份的旧写法先查."""
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(ActorAlias(actor_id=actor.id, name=alias, position=i) for i, alias in enumerate(aliases))
        await session.commit()
        await session.refresh(actor)
        assert await build_actor_lookup_names(session, actor) == expected
