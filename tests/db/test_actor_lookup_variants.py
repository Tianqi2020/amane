"""查找名: 真名在前, 日文异体字写法在后; 只用于查询, 不写回演员名与别名."""

import pytest

from amane.db.actor_lookup import build_actor_lookup_names
from amane.db.models import Actor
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
