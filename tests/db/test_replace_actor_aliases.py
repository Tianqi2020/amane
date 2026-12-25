"""(fork, Q44) 整表替换别名: 新旧别名完全相同时不删不插, 有任何不同照旧重写."""

import pytest
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.db.models import Actor, ActorAlias
from amane.db.repos.base import PERFORMER_FLAG_PENDING_KEY
from amane.db.repos.facet_helpers import RELINK_NAMES_KEY, replace_actor_aliases
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _rows(session: AsyncSession, actor: Actor) -> list[tuple[int | None, str, int, str]]:
    stmt = select(ActorAlias).where(col(ActorAlias.actor_id) == actor.id).order_by(col(ActorAlias.position))
    return [(r.id, r.name, r.position, r.match_key) for r in (await session.exec(stmt)).all()]


async def _actor(session: AsyncSession) -> Actor:
    actor = Actor(name="本名")
    session.add(actor)
    await session.flush()
    await replace_actor_aliases(session, actor, ["甲", "乙"])
    # 占住后面的行号: 重插就能从 id 看出来.
    other = Actor(name="別人")
    session.add(other)
    await session.flush()
    await replace_actor_aliases(session, other, ["丙"])
    session.info.clear()
    return actor


async def test_same_aliases_keep_rows_and_followups(repo: Repository) -> None:
    async with repo._session() as session:
        actor = await _actor(session)
        before = await _rows(session, actor)
        await replace_actor_aliases(session, actor, [" 甲 ", "乙", "甲", "本名"])  # 规整后与现有的一样
        assert await _rows(session, actor) == before
        # 后续动作照旧: 重算演员标记、给没挂上的影片补挂.
        assert session.info[PERFORMER_FLAG_PENDING_KEY] == {actor.id}
        assert session.info[RELINK_NAMES_KEY] == {"甲", "乙"}


@pytest.mark.parametrize("names", [["乙", "甲"], ["甲"], ["甲", "乙", "丁"], ["甲", "戊"], []])
async def test_different_aliases_are_rewritten(repo: Repository, names: list[str]) -> None:
    async with repo._session() as session:
        actor = await _actor(session)
        before = {row[0] for row in await _rows(session, actor)}
        await replace_actor_aliases(session, actor, names)
        after = await _rows(session, actor)
        assert [(r[1], r[2]) for r in after] == [(name, i) for i, name in enumerate(names)]
        assert not before & {row[0] for row in after}


@pytest.mark.parametrize("column", ["match_key", "position"])
async def test_stale_column_is_rewritten(repo: Repository, column: str) -> None:
    async with repo._session() as session:
        actor = await _actor(session)
        good = [(r[1], r[2], r[3]) for r in await _rows(session, actor)]
        connection = await session.connection()
        value = "'x'" if column == "match_key" else "position + 5"
        await connection.exec_driver_sql(f"UPDATE actor_aliases SET {column} = {value} WHERE name = '乙'")
        session.expire_all()
        await session.refresh(actor)
        await replace_actor_aliases(session, actor, ["甲", "乙"])
        assert [(r[1], r[2], r[3]) for r in await _rows(session, actor)] == good
