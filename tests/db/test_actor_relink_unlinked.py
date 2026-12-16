"""旧 NFO 独有的名字 (Q185) 先没挂上演员实体, 之后这个名字成了别名 / 建了实体 / 做了合并: 名单里有它的影片自动补挂, 不重刮."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import insert
from sqlmodel import col, select

from amane.db.models import ActorAlias, FacetKind, MetadataActor
from amane.db.repo_types import WriteMode
from amane.db.repos.facet_helpers import film_ids_with_unlinked_actor_names, relink_unlinked_actor_films

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F = "female"


def _snap(*names: str) -> dict[str, object]:
    return {"actors": [{"name": n, "gender": F} for n in names]}


def _raw(web: list[str], nfo: list[str]) -> dict[str, dict[str, object]]:
    return {"local_nfo": _snap(*nfo), "javdb": _snap(*web)}


async def _linked(repo: Repository, number: str) -> list[str]:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None and meta.id is not None
    async with repo._session() as session:
        ids = (
            await session.exec(
                select(col(MetadataActor.actor_id))
                .where(col(MetadataActor.metadata_id) == meta.id)
                .order_by(col(MetadataActor.position))
            )
        ).all()
    names = await repo.get_actor_names([int(i) for i in ids])
    return [names[int(i)] for i in ids]


async def _unlinked_film(repo: Repository, number: str = "R-1") -> None:
    await repo.upsert_metadata(number, actors=["甲", "旧名"], raw=_raw(["甲"], ["甲", "旧名"]))
    assert await _linked(repo, number) == ["甲"]  # 旧 NFO 独有的人没建实体 (Q185)


async def test_alias_added_later_relinks_the_film(repo: Repository) -> None:
    await _unlinked_film(repo)
    await repo.upsert_metadata("R-2", actors=["新名"])
    [owner] = await repo.get_actors_by_names(["新名"])
    assert owner.id is not None
    assert await repo.add_actor_alias(owner.id, "旧名")
    meta = await repo.get_metadata_by_number("R-1")
    assert meta is not None and meta.actors == ["甲", "新名"]  # 名单里换成展示名
    assert await _linked(repo, "R-1") == ["甲", "新名"]
    assert sorted(await repo.get_actor_film_numbers(owner.id)) == ["R-1", "R-2"]


async def test_entity_created_later_relinks_the_film(repo: Repository) -> None:
    await _unlinked_film(repo)
    await repo.upsert_metadata("R-3", actors=["旧名"])  # 别处写进来, 建出了展示名实体
    assert await _linked(repo, "R-1") == ["甲", "旧名"]


async def test_merge_that_brings_the_alias_relinks_the_film(repo: Repository) -> None:
    await _unlinked_film(repo)
    await repo.upsert_metadata("R-4", actors=["乙"])
    await repo.upsert_metadata("R-5", actors=["丙"])
    [b] = await repo.get_actors_by_names(["乙"])
    [c] = await repo.get_actors_by_names(["丙"])
    assert b.id and c.id
    assert await repo.add_actor_alias(c.id, "旧名")  # 丙有了别名 -> R-1 先挂到丙
    assert await _linked(repo, "R-1") == ["甲", "丙"]
    assert await repo.merge_facets(FacetKind.ACTOR, b.id, [c.id]) is not None
    assert await _linked(repo, "R-1") == ["甲", "乙"]


async def test_locked_cast_is_left_alone(repo: Repository) -> None:
    film = await repo.upsert_metadata("R-6", actors=["甲", "旧名"], raw=_raw(["甲"], ["甲", "旧名"]))
    assert film.id is not None
    await repo.update_metadata(film.id, mode=WriteMode.MANUAL, actors=["甲", "旧名"])  # 用户锁定名单
    await repo.upsert_metadata("R-7", actors=["新名"])
    [owner] = await repo.get_actors_by_names(["新名"])
    assert owner.id is not None
    await repo.add_actor_alias(owner.id, "旧名")
    meta = await repo.get_metadata_by_number("R-6")
    assert meta is not None and meta.actors == ["甲", "旧名"]


async def test_stock_scan_finds_and_relinks_films_without_any_trigger(repo: Repository) -> None:
    """存量: 别名早就在库里 (没有触发事件), 扫描 + 重挂也能补上, 不联网."""
    await _unlinked_film(repo)
    await repo.upsert_metadata("R-8", actors=["新名"])
    [owner] = await repo.get_actors_by_names(["新名"])
    assert owner.id is not None
    async with repo._write_session() as session:  # 核心 insert 不触发 ORM 事件: 模拟已存在的存量
        await session.exec(insert(ActorAlias).values(actor_id=owner.id, name="旧名", position=0))
        await session.commit()
    assert await _linked(repo, "R-1") == ["甲"]
    async with repo._write_session() as session:
        films = await film_ids_with_unlinked_actor_names(session)
        assert len(films) == 1
        assert len(await relink_unlinked_actor_films(session, films)) == 1
        await session.commit()
    assert await _linked(repo, "R-1") == ["甲", "新名"]
    async with repo._write_session() as session:  # 再扫一遍没有可补的
        assert await relink_unlinked_actor_films(session, await film_ids_with_unlinked_actor_names(session)) == []
        await session.commit()


async def test_candidate_scan_runs_after_commit_outside_the_write_lock(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B11: 找「名单里有这些名字的影片」要扫全部影片, 在提交后另做, 不在触发它的事务的写锁里; 一次提交里的名字合并成一批, 结果照常补挂."""
    import amane.db.repos.facet_helpers as helpers

    await _unlinked_film(repo)
    await repo.upsert_metadata("R-2", actors=["新名"])
    [owner] = await repo.get_actors_by_names(["新名"])
    assert owner.id is not None
    original = helpers.film_ids_with_actor_names
    seen: list[tuple[bool, tuple[str, ...]]] = []

    async def spy(session: object, names: object) -> list[int]:
        seen.append((repo._write_lock.locked(), tuple(sorted(names))))  # type: ignore[arg-type]
        return await original(session, names)  # type: ignore[arg-type]

    monkeypatch.setattr(helpers, "film_ids_with_actor_names", spy)
    assert await repo.add_actor_alias(owner.id, "旧名")
    assert seen == [(False, ("旧名",))]  # 只扫一次, 且扫描时没有持写锁
    assert await _linked(repo, "R-1") == ["甲", "新名"]
