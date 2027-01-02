"""(fork) 一个条目混了两个人: 按官方女优编号拆开、撤销、按编号认人."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlmodel import col, select

from amane.aggregate.actor_identity import fold_number, identity_key
from amane.aggregate.actor_split import SplitFilm, SplitPage, SplitPlan, is_mixed_page, page_mark, plan_split
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.actor_lookup import resolve_actor_by_name
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from amane.db.repo_types import MergeRecord, MetadataFacetChange
from amane.enums import SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler, ActorScrapePayload
from amane.handlers.rule_targets import ACTOR_TARGETS
from amane.lineage.guard import lineage_write
from tests.handlers.test_actor_identity_recheck import _Crawler, _Factory, _hot, _run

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
    # (fork) 拆分记录: 这部片拆走过 MIMI, 单一来源再写这个名字时当反证
    assert await repo.costar_split_names(films[2]) == {"MIMI"}
    assert await repo.costar_split_names(films[0]) == set()

    async with repo._session() as session:
        # 以后的署名按编号认人; 只写原名、带分出去那位编号的也归她
        known = await resolve_actor_by_name(session, "MIMI", create=False, person_ids=["11"])
        other = await resolve_actor_by_name(session, "MIMI", create=False, person_ids=["22"])
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()
    assert known is not None and known.id == new_id
    assert other is not None and other.id == actor_id

    await repo.revert_actor_corrections(batch)
    assert await repo.costar_split_names(films[2]) == set()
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


def _films(keep: str, move: str) -> list[SplitFilm]:
    return [
        SplitFilm(1, "AA-001", "2015-01-01", (("22", keep),)),
        SplitFilm(2, "AA-002", "2015-02-01", (("22", keep),)),
        SplitFilm(3, "BB-001", "2009-05-05", (("11", move),)),
    ]


def _page(site: str, name: str, *others: str, fanza: str = "", films: str = "", born: int | None = None) -> SplitPage:
    numbers = frozenset(fold_number(n) for n in films.split())
    return SplitPage(site=site, name=name, other_names=others, fanza=fanza, films=numbers, birth_year=born)


_TWO_PEOPLE = [
    _page("minnano", "乙野花子", fanza="11", born=1975),
    _page("wikidata", "甲川葉子", fanza="22", born=1990),
]


@pytest.mark.parametrize(
    ("sites", "action"),
    [(["javdb"], "split"), (["javdb", "javdb:jp"], "split"), (["javdb", "avbase"], "review")],
)
def test_only_two_source_groups_listing_both_names_block_the_split(sites: list[str], action: str) -> None:
    pages = [*_TWO_PEOPLE, *(_page(site, "甲川葉子", "乙野花子") for site in sites)]
    assert plan_split("甲川葉子", _films("甲川葉子", "乙野花子"), pages).action == action


@pytest.mark.parametrize(
    ("move", "taken", "new_name"),
    [
        ("乙野花子", [], "乙野花子"),
        ("乙野花子", ["乙野花子"], "乙野花子(2009)"),
        ("甲川葉子", [], "甲川葉子(2009)"),
    ],
)
def test_year_is_added_only_when_the_name_is_not_free(move: str, taken: list[str], new_name: str) -> None:
    plan = plan_split("甲川葉子", _films("甲川葉子", move), _TWO_PEOPLE, taken_names=taken)
    assert (plan.action, plan.new_name) == ("split", new_name)


@pytest.mark.parametrize(
    ("sites", "credit", "other_year", "action"),
    [
        (["sougouwiki", "javstash"], "甲川葉子", 1990, "none"),
        (["sougouwiki"], "甲川葉子（旧名花子）", 1990, "none"),
        (["sougouwiki"], "甲川葉子", 1990, "review"),
        (["sougouwiki", "minnano"], "甲川葉子", 1990, "review"),  # 同一来源组
        (["avwiki_perfect", "javstash"], "甲川葉子", 1990, "review"),  # 按名字归页的不算
        (["sougouwiki", "javstash"], "甲川葉子", 1991, "review"),
        ([], "甲川葉子（旧名花子）", 1990, "review"),
    ],
)
def test_same_name_is_one_person_only_with_two_sources(
    sites: list[str], credit: str, other_year: int, action: str
) -> None:
    pages = [_page(site, "甲川葉子", films="AA-001 BB-001", born=1990) for site in sites]
    pages.append(_page("avbase", "甲川葉子", born=other_year))
    plan = plan_split("甲川葉子", _films("甲川葉子", credit), pages)
    assert (plan.action, plan.same_person) == (action, action == "none")


def test_birth_year_alone_does_not_split_two_of_the_same_name() -> None:
    pages = [
        _page("javstash", "甲川葉子", films="AA-001", born=1990),
        _page("xslist", "甲川葉子", films="BB-001", born=1975),
    ]
    assert plan_split("甲川葉子", _films("甲川葉子", "甲川葉子"), pages).action == "review"


def test_display_name_pages_count_for_the_kept_side_and_one_covering_group_waits_for_review() -> None:
    pages = [
        _page("wikidata", "乙野花子", fanza="11", born=1975),
        _page("minnano", "甲川葉子", born=1990),
        _page("javstash", "甲川葉子", films="AA-001 BB-001"),
    ]
    films = _films("甲川葉子", "乙野花子")
    assert plan_split("甲川葉子", films, pages[:2]).action == "split"
    assert plan_split("甲川葉子", films, pages).action == "review"  # 只有一组盖住两边: 冲突, 不拆


def test_mixed_page_is_used_by_neither_side() -> None:
    pages = [
        *_TWO_PEOPLE,
        _page("avbase", "甲川葉子", films="AA-001 ZZ-001 ZZ-002"),
        _page("javdb", "乙野花子", "混页别名", films="ZZ-001 ZZ-002"),  # 库里的片一部也没有
    ]
    plan = plan_split("甲川葉子", _films("甲川葉子", "乙野花子"), pages)
    assert (plan.action, plan.drop_sites, "javdb" in plan.move_sites) == ("split", ("javdb",), False)
    assert plan.drop_names == {"混页别名"}
    assert not plan.move_used_shown


@pytest.mark.parametrize(("groups", "moved"), [(("minnano",), False), (("minnano", "javdb"), True)])
def test_film_without_official_id_moves_only_with_two_sources(groups: tuple[str, ...], moved: bool) -> None:
    written = tuple((g, "乙野花子") for g in groups)
    films = [*_films("甲川葉子", "乙野花子"), SplitFilm(9, "CC-001", None, (), written=written)]
    plan = plan_split("甲川葉子", films, _TWO_PEOPLE)
    assert (9 in plan.move_films) is moved


async def _split_row(repo: Repository, actor_id: int) -> ActorFieldReview:
    async with repo._session() as session:
        stmt = select(ActorFieldReview).where(col(ActorFieldReview.actor_id) == actor_id)
        return (await session.exec(stmt)).one()


async def _run_split_step(repo: Repository, actor_id: int) -> None:
    handler = ActorScrapeHandler(repo, AsyncMock(), AsyncMock(), HotSettings(), web_client=None)
    _, review = await handler._split_mixed(ActorScrapePayload(actor_id=actor_id, offline=True))
    assert review is None


async def _seed_one_person(repo: Repository) -> int:
    page = {"name": "甲川葉子", "birthday": "1990-01-02", "film_numbers": ["AA-001", "BB-001"]}
    async with repo._write_session() as session:
        actor = Actor(name="甲川葉子", raw={"sougouwiki": page, "javstash": page})
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        for number, pid in (("AA-001", "22"), ("BB-001", "11")):
            film = Metadata(number=number, actors=[actor.name], raw=_raw(actor.name, pid))
            session.add(film)
            await session.flush()
            assert film.id is not None
            session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=0))
        await session.commit()
        return actor.id


@pytest.mark.asyncio
async def test_pending_review_of_one_person_is_closed_and_can_reopen(repo: Repository) -> None:
    actor_id = await _seed_one_person(repo)
    old = SplitPlan("review", "两个编号", evidence={})
    await repo.save_actor_split_review(actor_id, old)

    await _run_split_step(repo, actor_id)
    row = await _split_row(repo, actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_no_conflict")

    await repo.save_actor_split_review(actor_id, old)
    row = await _split_row(repo, actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.PENDING, None)


@pytest.mark.asyncio
async def test_pending_review_is_closed_once_she_is_split(repo: Repository) -> None:
    actor_id, _ = await _seed(repo)
    await repo.save_actor_split_review(actor_id, SplitPlan("review", "两个编号", evidence={}))
    await _run_split_step(repo, actor_id)
    assert (await _split_row(repo, actor_id)).status is ActorFieldReviewStatus.RESOLVED


@pytest.mark.asyncio
async def test_rule_targets_actors_credited_under_two_official_ids(repo: Repository) -> None:
    mixed, _ = await _seed(repo)
    async with repo._write_session() as session:
        single = Actor(name="丙田桜")
        session.add(single)
        await session.commit()
        await session.refresh(single)
    assert single.id is not None
    assert await ACTOR_TARGETS["actor-split-rules"](repo, [mixed, single.id]) == {mixed}


@pytest.mark.asyncio
async def test_mixed_page_is_removed_and_comes_back_on_revert(repo: Repository) -> None:
    actor_id, _ = await _seed(repo)
    mixed = {"name": "甲野みみ", "film_numbers": ["AA-001"], "provider_ids": {"javdb": "x1"}}
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.raw = {**actor.raw, "javdb": mixed}
        actor.provider_ids = {"javdb": "x1"}
        session.add(actor)
        await session.commit()

    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id))
    assert new_id is not None
    old, new = await repo.get_actor(actor_id), await repo.get_actor(new_id)
    assert old is not None and new is not None
    assert "javdb" not in old.raw and "javdb" not in new.raw
    assert "javdb" not in old.provider_ids and "javdb" not in new.provider_ids
    assert await repo.films_of_split_actors()

    async with repo._session() as session:
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()
    await repo.revert_actor_corrections(batch)
    old = await repo.get_actor(actor_id)
    assert old is not None and "javdb" in old.raw and old.provider_ids.get("javdb") == "x1"


@pytest.mark.asyncio
async def test_split_halves_need_two_sources_on_each_others_films(repo: Repository) -> None:
    actor_id, films = await _seed(repo)
    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id))
    assert new_id is not None
    async with repo._write_session() as session:
        new = await session.get(Actor, new_id)
        assert new is not None
        new.image_urls = ["https://example.com/a.jpg"]
        session.add(new)
        await session.commit()
    wanted = {"甲野みみ": [new_id]}
    on_hers = await repo.costar_identity_check(wanted, "AA-001", exclude_metadata_id=films[0])
    elsewhere = await repo.costar_identity_check(wanted, "CC-001", exclude_metadata_id=10_000)
    assert on_hers["甲野みみ"][0] == "unknown"
    assert elsewhere["甲野みみ"][0] != "unknown"


@pytest.mark.parametrize(
    ("site", "page", "mixed"),
    [
        ("javdb", {"name": "改过名", "source_url": "https://mirror.example/actors/x1"}, True),  # 换镜像域名
        ("javdb", {"name": "甲野みみ", "source_url": "https://javdb.com/actors/x2"}, False),  # 换了一张页
        ("avbase", {"name": "甲野みみ", "source_url": "https://javdb.com/actors/x1"}, False),
    ],
)
def test_mixed_page_is_recognized_again(site: str, page: dict, mixed: bool) -> None:
    mark = page_mark("javdb", {"name": "甲野みみ", "source_url": "https://javdb.com/actors/x1/"})
    assert is_mixed_page([mark], site, page) is mixed


@pytest.mark.asyncio
async def test_mixed_page_fetched_again_is_used_by_neither_side_until_revert(repo: Repository) -> None:
    actor_id, films = await _seed(repo)
    page = ActorMetadata(
        name="甲野みみ",
        aliases=["混页别名"],
        film_numbers=["AA-001", "BB-001"],
        source_url="https://javdb.com/actors/x1",
    )
    async with repo._write_session() as session:
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.raw = {**actor.raw, "javdb": page.model_dump()}
        session.add(actor)
        await session.commit()
    plan = SplitPlan(
        "split",
        "测试",
        keep_id="22",
        move_id="11",
        new_name="甲野みみ",
        move_films=(films[2],),
        move_sites=("minnano",),
        drop_sites=("javdb",),
    )
    new_id = await repo.split_actor(actor_id, plan)
    assert new_id is not None

    async def scrape(who: int) -> Actor:
        factory = _Factory({"javdb": _Crawler(page)})
        await _run(repo, factory, _hot(SiteName.JAVDB, max_age=0), ActorScrapePayload(actor_id=who, use_cache=set()))
        actor = await repo.get_actor(who)
        assert actor is not None
        return actor

    for who in (actor_id, new_id):
        assert "javdb" not in (await scrape(who)).raw
        assert "混页别名" not in await repo.get_actor_aliases(who)

    async with repo._session() as session:
        batch = (await session.exec(select(ActorCorrection.batch_id))).one()
    await repo.revert_actor_corrections(batch)
    assert await repo.mixed_actor_pages(actor_id) == []
    async with repo._write_session() as session:  # 撤销放回的快照先去掉: 看刮削自己会不会再采用
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.raw = {s: v for s, v in actor.raw.items() if s != "javdb"}
        session.add(actor)
        await session.commit()
    assert "javdb" in (await scrape(actor_id)).raw


@pytest.mark.asyncio
async def test_films_waiting_in_an_alias_review_are_neither_counted_nor_moved(repo: Repository) -> None:
    """(fork) 按别名认、还在待审的片带着别人的编号: 不能连人带编号拆走."""
    actor_id = await _seed_one_person(repo)
    async with repo._write_session() as session:
        session.add(
            ActorFieldReview(
                actor_id=actor_id,
                field="alias:花子",
                kind=ActorFieldReviewKind.CONFLICT,
                status=ActorFieldReviewStatus.PENDING,
                candidates={"花子": ["BB-001"]},
            )
        )
        await session.commit()
    assert await repo.actors_with_two_official_ids([actor_id]) == set()
    plan = await repo.plan_actor_split(actor_id, forced=True)
    assert (plan.action, plan.reason) == ("none", "名下署名只有一个官方编号")


@pytest.mark.asyncio
async def test_mixed_page_credits_are_blocked_only_where_they_would_add_somebody(repo: Repository) -> None:
    """(fork) 混页署名: 库里没有这个名字的演员时不凭它新建; 名字指向拆开的另一位而片上挂着这一位时不凭它添人."""
    actor_id, films = await _seed(repo)
    assert await repo.get_blocked_mixed_credits(films[0]) == {}
    new_id = await repo.split_actor(actor_id, await repo.plan_actor_split(actor_id))
    async with repo._write_session() as session:
        [record] = (await session.exec(select(ActorCorrection))).all()
        session.add(Actor(name="涼南佳奈"))  # 库里已有: 折过字形的键也要查得到, 查到了就不挡
        names = ("甲野みみ", "丙川", identity_key("涼南佳奈"))
        marks = [{"site": "javdb", "id": "x", "path": "", "name": name} for name in names]
        record.evidence = {**(record.evidence or {}), "mixed_pages": marks}
        session.add(record)
        await session.commit()
    both = frozenset({"javdb"})
    blocked = await repo.get_blocked_mixed_credits(films[0])  # 片上是原来那位: 没挂着的人都不添
    assert blocked == {"甲野みみ": both, "丙川": both, identity_key("涼南佳奈"): both}
    assert await repo.get_blocked_mixed_credits(films[2]) == {
        "丙川": both,
        identity_key("涼南佳奈"): both,
    }  # 甲野みみ 本来就挂着
    [(old_keys, new_keys)] = await repo.get_split_pairs(films[0])  # 挂着哪一位的片都给两位各自的名字
    assert (old_keys, new_keys) == (await repo.get_split_pairs(films[2]))[0]
    assert identity_key("甲野みみ") in new_keys
    assert not old_keys & new_keys  # 两位共有的罗马字认不出是谁, 不算任何一位
    assert await repo.get_split_pairs(None) == []
    assert await repo.get_blocked_mixed_credits(None) == {"丙川": both}
    assert new_id is not None


@pytest.mark.asyncio
async def test_two_people_page_cannot_swap_one_for_the_other_in_a_film(repo: Repository) -> None:
    """(fork, Q334) 认定混着两个人的页所在的站, 片页拿乙顶了甲的位置: 乙的名字不能只凭这个站认."""

    def cast(*names: str) -> dict[str, object]:
        return {"actors": [{"name": n} for n in names]}

    async with repo._write_session() as session:
        first, second = Actor(name="小野寺舞"), Actor(name="野々宮みさと")
        session.add_all([first, second])
        await session.flush()
        assert first.id is not None
        session.add(
            ActorIdentityRecord(
                actor_id=first.id, site="javdb", evidence="none", status="unused", detail={"two_people": second.name}
            )
        )
        await session.commit()

    async def blocked(number: str, **raw: dict[str, object]) -> dict[str, frozenset[str]]:
        meta = await repo.upsert_metadata(number=number, raw=raw)
        return await repo.get_blocked_mixed_credits(meta.id)

    key = identity_key("野々宮みさと")
    assert await blocked("SS-1", javdb=cast("野々宮みさと", "甲"), javbus=cast("小野寺舞", "甲")) == {
        key: frozenset({"javdb"})
    }
    assert await blocked("SS-2", javdb=cast("野々宮みさと"), javbus=cast("別人")) == {}  # 没有别的来源写着甲
    assert (
        await blocked("SS-3", javdb=cast("野々宮みさと", "小野寺舞"), javbus=cast("小野寺舞")) == {}
    )  # 本来就是两个人
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if "two_people" in statement or "actor_identity_records" in statement:
            statements.append(statement)

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    try:
        await blocked("SS-1", javdb=cast("野々宮みさと", "甲"), javbus=cast("小野寺舞", "甲"))
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    assert statements
    assert all("actor_identity_records.actor_id IN" in s for s in statements)  # 只查相关的几位, 不扫整张表

    assert await repo.substituted_seat_films() == set()  # 片上没挂着乙
    await repo.upsert_metadata(number="SS-1", actors=["小野寺舞", "野々宮みさと"])
    assert len(await repo.substituted_seat_films()) == 1
