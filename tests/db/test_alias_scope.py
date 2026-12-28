"""(fork) 只靠别名认错人: 适用范围、作品表反证、改认、撤销, 写库时同样认."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.aggregate.actor_identity import fold_number
from amane.aggregate.alias_scope import AliasFilm, AliasHolder, Namesake, Verdict, in_scope, judge
from amane.crawlers.actor.sites.minnano import minnano_alias_scopes
from amane.db.alias_films import alias_owner
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorSiteId,
    Metadata,
    MetadataActor,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

_PAGE = """<div class="act-profile"><table>
<tr><td><span>別名</span><p>乙野さと（シロウトTV） （おつのさと / Otsuno Sato）</p></td></tr>
<tr><td><span>別名</span><p>丙川るみ(東京熱)</p></td></tr>
<tr><td><span>別名</span><p>丁田りさ （ていたりさ / teita risa）</p></td></tr>
<tr><td><span>別名</span><p>戊山あい（舞ワイフ） （ぼやまあい）</p></td></tr>
<tr><td><span>別名</span><p>戊山あい （ぼやまあい）</p></td></tr>
</table></div>"""


def test_minnano_alias_scopes() -> None:
    # 读音组不是范围; 同一个别名另有不带范围的一行时不算带范围
    assert minnano_alias_scopes(_PAGE) == {"乙野さと": ["シロウトTV"], "丙川るみ": ["東京熱"]}


def test_in_scope() -> None:
    assert in_scope(("シロウトTV",), "SIRO-2551", ())
    assert in_scope(("舞ワイフ",), "XX-001", ("舞ワイフ",))
    assert not in_scope(("シロウトTV",), "CLUB-508", ("変態紳士倶楽部",))


def _holder(**kw: object) -> AliasHolder:
    works = frozenset({fold_number("AA-001")})
    base: dict = {"name": "甲", "works": works, "complete": True, "person_ids": frozenset({"11"})}
    return AliasHolder(**{**base, **kw})


def _film(number: str, person_ids: frozenset[str] = frozenset()) -> AliasFilm:
    return AliasFilm(number=number, names=frozenset({"乙"}), person_ids=person_ids)


def test_judge() -> None:
    other = frozenset({"22"})
    assert judge(_film("BB-001", person_ids=other), _holder(), "乙", None).verdict is Verdict.MOVE
    assert (
        judge(_film("BB-001"), _holder(), "乙", Namesake(works=frozenset({fold_number("BB-001")}))).verdict
        is Verdict.MOVE
    )
    assert judge(_film("BB-001"), _holder(), "乙", Namesake()).verdict is Verdict.REVIEW
    assert judge(_film("BB-001", person_ids=other), _holder(complete=False), "乙", None).verdict is Verdict.REVIEW
    assert judge(_film("BB-001"), _holder(scopes=("某TV",)), "乙", None).verdict is Verdict.REVIEW
    # 作品表列着、没有另一位的迹象、她自己页面认这个名字、范围内: 都不动
    assert judge(_film("AA-001", person_ids=other), _holder(), "乙", None).verdict is Verdict.STAY
    assert judge(_film("BB-001"), _holder(), "乙", None).verdict is Verdict.STAY
    assert judge(_film("BB-001", person_ids=other), _holder(claimed=frozenset({"乙"})), "乙", None).verdict is (
        Verdict.STAY
    )
    scoped = _holder(scopes=("シロウトTV",))
    assert judge(_film("SIRO-9", person_ids=other), scoped, "乙", None).verdict is Verdict.STAY
    assert judge(_film("SIRO-9"), scoped, "乙", Namesake()).verdict is Verdict.STAY
    # 带范围、片在范围外、有以它为展示名的另一位: 归她; 署名带的是第三个编号的待审
    assert judge(_film("BB-001"), scoped, "乙", Namesake()).verdict is Verdict.MOVE
    third = _film("BB-001", person_ids=frozenset({"33"}))
    incomplete = _holder(scopes=("シロウトTV",), complete=False)
    assert judge(third, incomplete, "乙", Namesake(person_ids=other)).verdict is Verdict.REVIEW


def _raw(credit: str, pid: str | None) -> dict:
    entry = {"name": credit} if pid is None else {"name": credit, "source_person_id": pid}
    return {"r18dev:jp": {"actors": [entry]}}


_FILMS = (("AA-001", None), ("BB-001", "22"), ("CC-001", None))


async def _seed(repo: Repository, listed: tuple[tuple[str, str | None], ...] = _FILMS) -> tuple[int, dict[str, int]]:
    pages = {
        "sougouwiki": {"name": "甲野花", "film_numbers": ["AA-001", "SIRO-001"], "films_complete": True},
        "minnano": {
            "name": "甲野花",
            "provider_ids": {"fanza": "11"},
            "alias_scopes": {"乙野さと": ["シロウトTV"]},
        },
    }
    films: dict[str, int] = {}
    async with repo._write_session() as session:
        actor = Actor(name="甲野花", raw=pages, provider_ids={"fanza": "11"})
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add(ActorAlias(actor_id=actor.id, name="乙野さと", position=0))
        session.add(ActorSiteId(actor_id=actor.id, site="r18dev", site_person_id="11", name="甲野花", films=1))
        session.add(ActorSiteId(actor_id=actor.id, site="r18dev", site_person_id="22", name="甲野花", films=1))
        for number, pid in listed:
            film = Metadata(number=number, actors=["甲野花"], raw=_raw("乙野さと", pid))
            session.add(film)
            await session.flush()
            assert film.id is not None
            films[number] = film.id
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=0))
        await session.commit()
    return actor.id, films


async def _cast(repo: Repository, metadata_id: int) -> list[str]:
    async with repo._session() as session:
        film = await session.get(Metadata, metadata_id)
        assert film is not None
        return list(film.actors)


@pytest.mark.asyncio
async def test_reassign_review_and_revert(repo: Repository) -> None:
    # 库里没有以这个写法为展示名的人, 本次也没有别的片会建出她: 范围外的片进待审
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    assert await repo.alias_reassign_candidates([actor_id]) == {actor_id}
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert not plan.move
    assert set(plan.review) == {films["CC-001"]}
    assert await repo.apply_alias_reassign(plan) is None
    async with repo._session() as session:
        review = (await session.exec(select(ActorFieldReview))).one()
        assert review.candidates == {"乙野さと": ["CC-001"]}

    # 多了一部带另一个官方编号的片: 要建出那一位, 待审的同一次归给她, 待审结案
    async with repo._write_session() as session:
        film = Metadata(number="BB-001", actors=["甲野花"], raw=_raw("乙野さと", "22"))
        session.add(film)
        await session.flush()
        assert film.id is not None
        films["BB-001"] = film.id
        session.add(MetadataActor(metadata_id=film.id, actor_id=actor_id, position=0))
        await session.commit()
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert set(plan.move) == {films["BB-001"], films["CC-001"]}
    assert not plan.review
    target = await repo.apply_alias_reassign(plan)
    assert target is not None
    assert await _cast(repo, films["BB-001"]) == ["乙野さと"]
    assert await _cast(repo, films["CC-001"]) == ["乙野さと"]
    assert await _cast(repo, films["AA-001"]) == ["甲野花"]
    async with repo._session() as session:
        ids = await session.exec(select(ActorSiteId.site_person_id).where(col(ActorSiteId.actor_id) == target))
        assert list(ids.all()) == ["22"]
        review = (await session.exec(select(ActorFieldReview))).one()
        assert review.status.value == "resolved"
        correction = (await session.exec(select(ActorCorrection))).one()

    reverted = await repo.revert_actor_corrections(correction.batch_id)
    assert not reverted.skipped
    assert await _cast(repo, films["BB-001"]) == ["甲野花"]
    # 撤销过的不再改认
    assert await repo.plan_alias_reassign(actor_id) == []


@pytest.mark.asyncio
async def test_write_path(repo: Repository) -> None:
    actor_id, films = await _seed(repo)
    async with repo._session() as session:
        holder = await session.get(Actor, actor_id)
        moved = await session.get(Metadata, films["BB-001"])
        listed = await session.get(Metadata, films["AA-001"])
        assert holder is not None and moved is not None and listed is not None
        assert await alias_owner(session, moved, "乙野さと", holder) == (None, holder)
        assert await alias_owner(session, listed, "乙野さと", holder) == (holder, None)
        siro = Metadata(number="SIRO-001", actors=[], raw=_raw("乙野さと", None))
        other = Actor(name="乙野さと")
        # 展示名是这个写法的另一位在, 范围内的片仍归带范围别名的那一位
        owner, _ = await alias_owner(session, siro, "乙野さと", other)
        assert owner is not None and owner.id == actor_id
