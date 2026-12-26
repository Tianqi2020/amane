"""(fork) 一个条目混了两个人: 按官方女优编号拆开、撤销、按编号认人."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.actor_lookup import resolve_actor_by_name
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from amane.db.repo_types import MergeRecord, MetadataFacetChange
from amane.handlers.actor_scrape import unheld_split
from amane.lineage.guard import lineage_write

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _raw(credit: str, pid: str) -> dict:
    return {"r18dev:jp": {"actors": [{"name": credit, "source_person_id": pid}]}}


async def _seed(repo: Repository) -> tuple[int, list[int]]:
    pages = {
        "avbase": {"name": "MIMI", "birthday": "1990-01-02", "film_numbers": ["AA-001", "AA-002", "AA-003"]},
        "minnano": {
            "name": "甲野みみ",
            "birthday": "1975-03-04",
            "aliases": ["こうのみみ"],
            "provider_ids": {"fanza": "11"},
        },
        "wikidata": {"name": "MIMI", "provider_ids": {"fanza": "22"}},
    }
    async with repo._write_session() as session:
        actor = Actor(name="MIMI", raw=pages, birthday="1975-03-04", field_sources={"birthday": "minnano"})
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        for position, name in enumerate(["甲野みみ", "こうのみみ"]):
            session.add(ActorAlias(actor_id=actor.id, name=name, position=position))
        films = []
        specs = [("AA-001", "MIMI", "22"), ("AA-002", "MIMI", "22"), ("BB-001", "MIMI（甲野みみ）", "11")]
        for number, credit, pid in specs:
            film = Metadata(number=number, actors=["MIMI"], raw=_raw(credit, pid), release="2009-05-05")
            session.add(film)
            await session.flush()
            assert film.id is not None
            films.append(film.id)
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=0))
        # 以前把「甲野みみ」并进了 MIMI: 拆走的片不能再靠这条记忆归回去
        record = MergeRecord(
            canonical="MIMI",
            sources=["甲野みみ"],
            changes=[MetadataFacetChange(metadata_id=films[2], before=["甲野みみ"], after=["MIMI"])],
        )
        session.add(
            FacetDedupReview(
                kind=FacetKind.ACTOR,
                names=["MIMI", "甲野みみ"],
                source=FacetDedupSource.SOUGOUWIKI,
                status=FacetDedupStatus.AUTO_MERGED,
                affected=record.model_dump(mode="json"),
            )
        )
        await session.commit()
    return actor.id, films


async def _links(repo: Repository, metadata_id: int) -> tuple[list[int], list[str]]:
    async with repo._session() as session:
        ids = await session.exec(select(MetadataActor.actor_id).where(col(MetadataActor.metadata_id) == metadata_id))
        film = await session.get(Metadata, metadata_id)
        assert film is not None
        return list(ids.all()), list(film.actors)


@pytest.mark.asyncio
async def test_split_and_revert(repo: Repository) -> None:
    actor_id, films = await _seed(repo)
    plan = await repo.plan_actor_split(actor_id)
    assert (plan.action, plan.move_id, plan.new_name) == ("split", "11", "甲野みみ")

    new_id = await repo.split_actor(actor_id, plan)
    assert new_id is not None
    assert await _links(repo, films[2]) == ([new_id], ["甲野みみ"])
    assert await _links(repo, films[0]) == ([actor_id], ["MIMI"])
    old, new = await repo.get_actor(actor_id), await repo.get_actor(new_id)
    assert old is not None and new is not None
    assert old.birthday is None and "minnano" not in old.raw and "minnano" in new.raw
    assert "甲野みみ" not in await repo.get_actor_aliases(actor_id)
    assert (await repo.plan_actor_split(actor_id)).action == "none"

    async with repo._session() as session:
        # 以后的署名按编号认人; 只写原名、带分出去那位编号的也归她
        known = await resolve_actor_by_name(session, "MIMI", create=False, person_ids=["11"])
        other = await resolve_actor_by_name(session, "MIMI", create=False, person_ids=["22"])
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()
    assert known is not None and known.id == new_id
    assert other is not None and other.id == actor_id

    await repo.revert_actor_corrections(batch)
    assert await repo.get_actor(new_id) is None
    assert await _links(repo, films[2]) == ([actor_id], ["MIMI"])
    old = await repo.get_actor(actor_id)
    assert old is not None and old.birthday == "1975-03-04" and "minnano" in old.raw
    assert await repo.get_actor_aliases(actor_id) == ["甲野みみ", "こうのみみ"]
    assert (await repo.plan_actor_split(actor_id)).action == "none"  # 撤销过的不再拆


@pytest.mark.asyncio
async def test_revert_keeps_what_changed_after_the_split(repo: Repository) -> None:
    actor_id, films = await _seed(repo)
    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id))
    assert new_id is not None
    async with lineage_write("manual"), repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        film = await session.get(Metadata, films[2])
        assert actor is not None and film is not None
        actor.birthday = "1991-01-01"
        session.add(ActorAlias(actor_id=actor_id, name="后加的别名", position=9))
        film.actors = [*film.actors, "人工补的共演"]
        session.add_all([actor, film])
        await session.commit()
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()

    result = await repo.revert_actor_corrections(batch)
    assert result.done == 1
    old = await repo.get_actor(actor_id)
    assert old is not None and old.birthday == "1991-01-01"
    assert "后加的别名" in await repo.get_actor_aliases(actor_id)
    assert (await _links(repo, films[2]))[1] == ["MIMI", "人工补的共演"]


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_held_films_are_never_split(repo: Repository, monkeypatch: pytest.MonkeyPatch, readable: bool) -> None:
    actor_id, films = await _seed(repo)

    async def held(_ids: object) -> set[int]:
        if not readable:
            raise OSError("boom")
        return {films[2]}

    monkeypatch.setattr(repo, "held_metadata_ids", held)
    plan = await unheld_split(repo, await repo.plan_actor_split(actor_id))
    assert plan.action == ("review" if readable else "none")


@pytest.mark.asyncio
async def test_user_can_force_a_split_that_was_undone(repo: Repository) -> None:
    """(fork) 用户点「拆开」不受「撤销过」与独立证据的限制; 自动拆分仍不再拆."""
    actor_id, _ = await _seed(repo)
    assert await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id)) is not None
    async with repo._session() as session:
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()
    await repo.revert_actor_corrections(batch)
    assert (await repo.plan_actor_split(actor_id)).action == "none"
    assert (await repo.plan_actor_split(actor_id, forced=True)).action == "split"


@pytest.mark.asyncio
async def test_films_listed_by_many_follow_page_changes(repo: Repository) -> None:
    """合集按列着它的演员人数算, 同一位的几个站只算一次; 资料页改了马上按新的算."""

    async def add(name: str, *pages: list[str]) -> int:
        async with repo._write_session() as session:
            raw = {f"site{i}": {"name": name, "film_numbers": films} for i, films in enumerate(pages)}
            actor = Actor(name=name, raw=raw)
            session.add(actor)
            await session.commit()
            await session.refresh(actor)
            assert actor.id is not None
            return actor.id

    await add("甲", ["ABC-001", "ABC-002"], ["abc001"])
    second = await add("乙", ["ABC-001", "1ABC-002"])
    assert await repo.films_listed_by_many(["abc001", "abc002", "zzz009"], actors=2) == {"abc001"}
    async with repo._write_session() as session:
        actor = await session.get(Actor, second)
        assert actor is not None
        actor.raw = {"site0": {"name": "乙", "film_numbers": ["ABC-002"]}}
        session.add(actor)
        await session.commit()
    assert await repo.films_listed_by_many(["abc001", "abc002"], actors=2) == {"abc002"}
    assert await repo.films_listed_by_many([], actors=2) == set()
