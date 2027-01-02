"""(fork) 只靠别名认错人: 适用范围、作品表反证、改认、撤销, 写库时同样认."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.aggregate.actor_identity import fold_number
from amane.aggregate.actor_split import page_mark
from amane.aggregate.alias_scope import AliasFilm, AliasHolder, Namesake, Verdict, in_scope, is_scope_label, judge
from amane.crawlers.actor.sites.minnano import minnano_alias_scopes
from amane.db.alias_films import DECLINE_PREFIX, alias_owner, load_holder
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    ActorSiteId,
    FacetDedupReview,
    FacetDedupStatus,
    Metadata,
    MetadataActor,
)
from amane.db.repos import ActorFieldAlreadyResolved
from amane.db.repos.alias_reassign import new_alias_batch
from amane.db.repos.facet_helpers import clean_actor_names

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
    base: dict = {"name": "甲", "works": works, "complete_until": "2024-06-01", "person_ids": frozenset({"11"})}
    return AliasHolder(**{**base, **kw})


def _film(number: str, person_ids: frozenset[str] = frozenset(), release: str = "2020-01-01") -> AliasFilm:
    return AliasFilm(number=number, names=frozenset({"乙"}), person_ids=person_ids, release=release)


def test_judge() -> None:
    other = frozenset({"22"})
    assert judge(_film("BB-001", person_ids=other), _holder(), "乙", None).verdict is Verdict.MOVE
    assert (
        judge(_film("BB-001"), _holder(), "乙", Namesake(works=frozenset({fold_number("BB-001")}))).verdict
        is Verdict.MOVE
    )
    assert judge(_film("BB-001"), _holder(), "乙", Namesake()).verdict is Verdict.REVIEW
    assert judge(_film("BB-001", person_ids=other), _holder(complete_until=""), "乙", None).verdict is Verdict.REVIEW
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
    incomplete = _holder(scopes=("シロウトTV",), complete_until="")
    assert judge(third, incomplete, "乙", Namesake(person_ids=other)).verdict is Verdict.REVIEW


def _raw(credit: str, pid: str | None) -> dict:
    entry = {"name": credit} if pid is None else {"name": credit, "source_person_id": pid}
    return {"r18dev:jp": {"actors": [entry]}}


_FILMS = (("AA-001", None), ("BB-001", "22"), ("CC-001", None))


async def _seed(repo: Repository, listed: tuple[tuple[str, str | None], ...] = _FILMS) -> tuple[int, dict[str, int]]:
    pages = {
        "sougouwiki": {
            "name": "甲野花",
            "film_numbers": ["AA-001", "SIRO-001"],
            "films_complete": True,
            "fetched_at": "2024-06-01T00:00:00+00:00",
        },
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
            film = Metadata(number=number, actors=["甲野花"], raw=_raw("乙野さと", pid), release="2020-01-01")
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
        film = Metadata(number="BB-001", actors=["甲野花"], raw=_raw("乙野さと", "22"), release="2020-01-01")
        session.add(film)
        await session.flush()
        assert film.id is not None
        films["BB-001"] = film.id
        session.add(MetadataActor(metadata_id=film.id, actor_id=actor_id, position=0))
        await session.commit()
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert set(plan.move) == {films["BB-001"], films["CC-001"]}
    assert not plan.review
    done = await repo.apply_alias_reassign(plan)
    assert done is not None
    target, moved = done
    assert set(moved) == set(plan.move)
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


def test_absence_needs_a_list_taken_after_release() -> None:
    other = frozenset({"22"})
    assert judge(_film("BB-001", other, "2024-06-01"), _holder(), "乙", None).verdict is Verdict.MOVE
    for release in ("2024-06-02", ""):
        assert judge(_film("BB-001", other, release), _holder(), "乙", None).verdict is Verdict.REVIEW
    listed = Namesake(works=frozenset({fold_number("BB-001")}))
    assert judge(_film("BB-001", release="2025-01-01"), _holder(), "乙", listed).verdict is Verdict.REVIEW


def test_scope_matches_whole_words_and_prefixes() -> None:
    assert in_scope(("ARA",), "XX-001", ("MGS / ARA",))
    assert not in_scope(("ARA",), "XX-001", ("PARADISE TV",))
    assert in_scope(("SODクリエイト",), "XX-001", ("SODクリエイト女子",))
    assert not in_scope(("S1",), "XX-001", ("S1ab",))
    assert in_scope(("シロウトTV・ナンパTV",), "XX-001", ("ナンパTV",))
    assert not in_scope(("X",), "XX-001", ("X",))
    for note in ("デビュー前", "旧名&別名", "アイドル", "元・アイドル", "吉原ソープ", "2022年", "DMMでの表記"):
        assert not is_scope_label(note), note
    for label in ("舞ワイフ", "熟女JAPAN", "カリビアンコム", "シロウトTV", "東京熱", "S1", "俺の素人"):
        assert is_scope_label(label), label
    page = _PAGE.replace("丙川るみ(東京熱)", "丙川るみ(デビュー前)")
    assert minnano_alias_scopes(page) == {"乙野さと": ["シロウトTV"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["held", "unchecked"])
async def test_pages_not_adopted_do_not_move_films(repo: Repository, status: str) -> None:
    actor_id, films = await _seed(repo, (("BB-001", "22"),))
    async with repo._write_session() as session:
        session.add(ActorIdentityRecord(actor_id=actor_id, site="sougouwiki", evidence="none", status=status))
        await session.commit()
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert not plan.move
    assert set(plan.review) == {films["BB-001"]}
    async with repo._session() as session:
        holder = await session.get(Actor, actor_id)
        assert holder is not None
        side = await load_holder(session, holder, "乙野さと")
    # 偏保守的两项照样看没采用的页面
    assert side.complete_until == ""
    assert fold_number("AA-001") in side.works
    assert "甲野花" in side.claimed


@pytest.mark.asyncio
async def test_mixed_page_is_not_evidence(repo: Repository) -> None:
    actor_id, _ = await _seed(repo, (("BB-001", "22"),))
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        mark = page_mark("sougouwiki", actor.raw["sougouwiki"])
        session.add(
            ActorCorrection(
                batch_id="split-x",
                actor_id=actor_id,
                kind="split",
                target="x",
                old_value={},
                new_value={"actor_id": 0},
                evidence={"mixed_pages": [mark]},
                applied_by="actor_split",
            )
        )
        await session.commit()
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert not plan.move


@pytest.mark.asyncio
async def test_write_path_records_review_and_no_apart_row(repo: Repository) -> None:
    actor_id, _ = await _seed(repo, ())
    async with repo._write_session() as session:
        holder = await session.get(Actor, actor_id)
        assert holder is not None
        # 去掉适用范围, 只看作品表
        holder.raw = {**holder.raw, "minnano": {"name": "甲野花", "provider_ids": {"fanza": "11"}}}
        session.add(holder)
        newer = Metadata(number="NEW-001", actors=["乙野さと"], raw=_raw("乙野さと", "22"), release="2025-01-01")
        old = Metadata(number="OLD-001", actors=["乙野さと"], raw=_raw("乙野さと", "22"), release="2020-01-01")
        session.add_all([newer, old])
        await session.flush()
        assert await alias_owner(session, newer, "乙野さと", holder, record_review=True) == (holder, None)
        assert await alias_owner(session, old, "乙野さと", holder, record_review=True) == (None, holder)
        assert await clean_actor_names(session, old) == ["乙野さと"]
        await session.commit()
    async with repo._session() as session:
        review = (await session.exec(select(ActorFieldReview))).one()
        assert review.field == "alias:乙野さと"
        assert review.candidates == {"乙野さと": ["NEW-001"]}
        assert (await session.exec(select(FacetDedupReview))).all() == []


@pytest.mark.asyncio
async def test_revert_merges_ids_reports_missing_and_withdraws_apart_row(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("BB-001", "22"), ("CC-001", "22")))
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert await repo.apply_alias_reassign(plan) is not None
    async with repo._write_session() as session:
        row = (await session.exec(select(FacetDedupReview))).one()
        assert row.reason.startswith(DECLINE_PREFIX)
        # 改认之后又给原来那位记过同一个编号, 改认去的那位也丢了一部片
        session.add(ActorSiteId(actor_id=actor_id, site="r18dev", site_person_id="22", name="甲野花", films=2))
        link = (
            await session.exec(select(MetadataActor).where(col(MetadataActor.metadata_id) == films["CC-001"]))
        ).one()
        await session.delete(link)
        correction = (await session.exec(select(ActorCorrection))).one()
        await session.commit()
    result = await repo.revert_actor_corrections(correction.batch_id)
    assert any("CC-001" in line for line in result.skipped)
    async with repo._session() as session:
        rows = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.site_person_id) == "22"))).all()
        assert [(r.actor_id, r.films) for r in rows] == [(actor_id, 3)]
        assert (await session.exec(select(FacetDedupReview))).one().status is FacetDedupStatus.WITHDRAWN


@pytest.mark.asyncio
async def test_reject_review_moves_films_and_can_be_undone(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)
    async with repo._session() as session:
        review = (await session.exec(select(ActorFieldReview))).one()
    assert review.id is not None
    done = await repo.reject_alias_review(review.id, new_alias_batch(actor_id))
    assert done is not None
    assert await _cast(repo, films["CC-001"]) == ["乙野さと"]
    assert await _cast(repo, films["AA-001"]) == ["甲野花"]
    with pytest.raises(ActorFieldAlreadyResolved):
        await repo.reject_alias_review(review.id, new_alias_batch(actor_id))
    async with repo._session() as session:
        correction = (await session.exec(select(ActorCorrection))).one()
        row = await session.get(ActorFieldReview, review.id)
        assert row is not None and row.resolution == "rejected"
    names = await repo.alias_revert_names(correction.batch_id)
    assert names is not None and [c.metadata_id for c in names.changes] == [films["CC-001"]]
    assert not (await repo.revert_actor_corrections(correction.batch_id)).skipped
    assert await _cast(repo, films["CC-001"]) == ["甲野花"]
    assert await repo.alias_revert_names(correction.batch_id) is None
    # Q592②B: 撤回以后待审行回到待审, 能重新判
    async with repo._session() as session:
        row = await session.get(ActorFieldReview, review.id)
        assert row is not None
        assert (row.status, row.resolution, row.resolved_at) == (ActorFieldReviewStatus.PENDING, None, None)
    assert await repo.reject_alias_review(review.id, new_alias_batch(actor_id)) is not None


@pytest.mark.asyncio
async def test_two_aliases_of_one_holder(repo: Repository) -> None:
    actor_id, _ = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=actor_id, name="丙川るみ", position=1))
        await session.commit()
    assert await repo.alias_reassign_candidates([actor_id]) == {actor_id}


@pytest.mark.asyncio
async def test_film_waiting_for_review_does_not_split_her(repo: Repository) -> None:
    """as 与拆人叠加: 转待审的片留在她名下、署名带别人的编号; 这条编号不算数, 拆人规则不拆、不提审."""
    actor_id, films = await _seed(repo, ())
    listed = (("AA-001", "甲野花", "11", "2020-01-01"), ("NEW-001", "乙野さと", "22", "2025-01-01"))
    async with repo._write_session() as session:
        for number, name, pid, release in listed:
            film = Metadata(number=number, actors=["甲野花"], raw=_raw(name, pid), release=release)
            session.add(film)
            await session.flush()
            assert film.id is not None
            films[number] = film.id
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor_id, position=0))
        await session.commit()
    [plan] = await repo.plan_alias_reassign(actor_id)
    assert set(plan.review) == {films["NEW-001"]}
    assert not plan.move
    await repo.apply_alias_reassign(plan)
    # 别名待审里的片不计编号 (是不是她的没定): 她只剩一个编号, 不进拆人规则的候选, 结论是不动
    assert await repo.actors_with_two_official_ids([actor_id]) == set()
    split = await repo.plan_actor_split(actor_id)
    assert split.action == "none", split.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["kept", "rejected"])
async def test_a_stale_plan_leaves_the_users_decision_alone(repo: Repository, resolution: str) -> None:
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)
    async with repo._write_session() as session:  # 计划算完之后用户结了案
        review = (await session.exec(select(ActorFieldReview))).one()
        review.status = ActorFieldReviewStatus.RESOLVED
        review.resolution = resolution
        session.add(review)
        await session.commit()
    assert await repo.apply_alias_reassign(plan) is None
    async with repo._session() as session:
        row = (await session.exec(select(ActorFieldReview))).one()
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, resolution)
    assert await _cast(repo, films["CC-001"]) == ["甲野花"]


@pytest.mark.asyncio
async def test_only_films_actually_moved_are_reported(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("BB-001", "22"), ("CC-001", "22")))
    [plan] = await repo.plan_alias_reassign(actor_id)
    async with repo._write_session() as session:  # 计划算完之后有一部已经不在她名下
        link = (
            await session.exec(select(MetadataActor).where(col(MetadataActor.metadata_id) == films["CC-001"]))
        ).one()
        await session.delete(link)
        await session.commit()
    done = await repo.apply_alias_reassign(plan)
    assert done is not None and done[1] == (films["BB-001"],)


async def _add_film(repo: Repository, actor_id: int, number: str, pid: str | None) -> int:
    async with repo._write_session() as session:
        film = Metadata(number=number, actors=["甲野花"], raw=_raw("乙野さと", pid), release="2020-01-01")
        session.add(film)
        await session.flush()
        assert film.id is not None
        session.add(MetadataActor(metadata_id=film.id, actor_id=actor_id, position=0))
        await session.commit()
        return film.id


async def _reviews(repo: Repository) -> dict[str, tuple[ActorFieldReviewStatus, list[str]]]:
    async with repo._session() as session:
        rows = (await session.exec(select(ActorFieldReview))).all()
    return {r.field: (r.status, r.candidates["乙野さと"]) for r in rows}


@pytest.mark.asyncio
async def test_only_new_films_are_asked_again_after_kept(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)
    async with repo._session() as session:
        first = (await session.exec(select(ActorFieldReview))).one()
    assert first.id is not None
    await repo.resolve_actor_field_review(first.id)
    films["DD-001"] = await _add_film(repo, actor_id, "DD-001", None)
    for found in await repo.plan_alias_reassign(actor_id):
        assert films["CC-001"] not in {*found.move, *found.review}
        await repo.apply_alias_reassign(found)
    reviews = await _reviews(repo)
    assert reviews["alias:乙野さと"] == (ActorFieldReviewStatus.RESOLVED, ["CC-001"])
    assert reviews["alias:乙野さと#2"] == (ActorFieldReviewStatus.PENDING, ["DD-001"])
    assert await _cast(repo, films["DD-001"]) == ["甲野花"]
    # 第二条也能判「不是她的」, 第三批新片再开第三条
    async with repo._session() as session:
        second = (
            await session.exec(select(ActorFieldReview).where(col(ActorFieldReview.field) == "alias:乙野さと#2"))
        ).one()
    assert second.id is not None
    await repo.reject_alias_review(second.id, new_alias_batch(actor_id))
    assert await _cast(repo, films["DD-001"]) == ["乙野さと"]


@pytest.mark.asyncio
async def test_new_film_with_another_id_is_asked_not_moved(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)
    async with repo._session() as session:
        first = (await session.exec(select(ActorFieldReview))).one()
    assert first.id is not None
    await repo.resolve_actor_field_review(first.id)
    films["BB-001"] = await _add_film(repo, actor_id, "BB-001", "22")  # 带另一个官方编号: 没判过时会直接挪
    async with repo._session() as session:
        holder = await session.get(Actor, actor_id)
        new, old = await session.get(Metadata, films["BB-001"]), await session.get(Metadata, films["CC-001"])
        assert holder is not None and new is not None and old is not None
        assert await alias_owner(session, new, "乙野さと", holder) == (holder, None)
        assert await alias_owner(session, old, "乙野さと", holder) == (holder, None)
    for found in await repo.plan_alias_reassign(actor_id):
        assert not found.move
        await repo.apply_alias_reassign(found)
    assert (await _reviews(repo))["alias:乙野さと#2"] == (ActorFieldReviewStatus.PENDING, ["BB-001"])
    assert await _cast(repo, films["BB-001"]) == ["甲野花"]


@pytest.mark.asyncio
async def test_sure_new_film_moves_after_rejected(repo: Repository) -> None:
    actor_id, films = await _seed(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)
    async with repo._session() as session:
        first = (await session.exec(select(ActorFieldReview))).one()
    assert first.id is not None
    await repo.reject_alias_review(first.id, new_alias_batch(actor_id))
    films["DD-001"] = await _add_film(repo, actor_id, "DD-001", None)
    for found in await repo.plan_alias_reassign(actor_id):
        assert set(found.move) == {films["DD-001"]} and not found.review
        await repo.apply_alias_reassign(found)
    assert await _cast(repo, films["DD-001"]) == ["乙野さと"]
    assert await _reviews(repo) == {"alias:乙野さと": (ActorFieldReviewStatus.RESOLVED, ["CC-001"])}
