"""主合并拿掉的单站名字要变成可处理的待审共演行 (带来源站与原写法), 不能只留一条警告就消失 (用户 12-18「短名单站进待审」)."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.crawlers.models import FilmActor, SearchQuery
from amane.enums import ActorGender
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, NUMBER, _film, _full_dmm, _priority

A, B = "女優甲", "女優乙"
SHORT = "あいり"


def _f(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


async def _run(**kw: object):
    crawlers = {
        DMM: MockCrawler(_full_dmm().model_copy(update={"actors": _f(A, SHORT)})),
        DB: MockCrawler(_film(actors=_f(A, B))),
        BUS: MockCrawler(_film(actors=_f(A, B))),
    }
    return await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[], **kw)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_single_site_short_name_becomes_a_pending_costar_row() -> None:
    result = await _run(costar_supplement=False)
    assert [a.name for a in result.metadata.actors] == [A, B]
    row = next(e for e in result.costars if e["name"] == SHORT)
    assert (row["status"], row["reason"]) == ("pending", "short_name")
    assert row["written"] == {DMM: SHORT} and row["groups"] == [DMM]


@pytest.mark.asyncio
async def test_no_row_when_recording_is_off() -> None:
    result = await _run(costar_supplement=False, costar_record=False)
    assert all(e["name"] != SHORT for e in result.costars)


def test_held_name_already_in_the_final_cast_gets_no_pending_row() -> None:
    from types import SimpleNamespace

    from amane.aggregate.engine import _all_costars

    state = SimpleNamespace(
        costars=[],
        costar_record=True,
        actor_identity={},
        result=SimpleNamespace(actors=_f("めぐり（藤浦めぐ）")),
        held_costars=[{"name": "めぐり"}, {"name": SHORT}],
        replaced_costars=[],
        unsettled_costars=[],
        ruled_costars=None,
    )
    assert [e["name"] for e in _all_costars(state)] == [SHORT]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_single_site_name_is_replaced_once_the_rescue_source_completes_two_groups() -> None:
    """DVDES-940 型: 前两段只有一个站点组 (javbus) 列了已知实体, 第三段的 avbase 又用另一个别名列了它: 换掉只有 javdb 列的写法, 被换掉的名字记待审."""
    from amane.aggregate.actor_merge import ActorEntity
    from amane.aggregate.rescue import CostarIdentity

    lost, one, other = "月島杏奈", "舞川セナ", "川瀬麻衣"
    entity = ActorEntity(ids=frozenset({7}))

    async def identity(names):  # type: ignore[no-untyped-def]
        return {n: entity for n in names if n in {one, other}}

    async def check(wanted):  # type: ignore[no-untyped-def]
        return {n: (CostarIdentity.UNKNOWN, frozenset()) for n in wanted}

    avb = "avbase"
    crawlers = {
        DMM: MockCrawler(_full_dmm().model_copy(update={"actors": []})),
        DB: MockCrawler(_film(actors=_f(A, lost))),
        BUS: MockCrawler(_film(actors=_f(A, one))),
        avb: MockCrawler(_film(actors=_f(A, other))),
    }
    result = await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS]),
        rescue_sites=[avb],
        load_actor_identity=identity,
        check_costar_identity=check,
    )
    names = [a.name for a in result.metadata.actors]
    assert lost not in names and A in names and (one in names or other in names)
    row = next(e for e in result.costars if e["name"] == lost)
    assert (row["status"], row["reason"]) == ("pending", "single_source") and row["written"] == {DB: lost}


@pytest.mark.asyncio
async def test_short_single_site_name_is_widened_by_the_rescue_sources() -> None:
    """SGA-125 型: 前两段只有 prestige 写短名, 第三段 avbase 与 avwiki 都写同一人的全名: 名单上换成全名写法, 不记待审."""
    from amane.aggregate.actor_merge import ActorEntity
    from amane.aggregate.rescue import CostarIdentity

    short, full = "ほのか", "辻井ほのか"
    ids = ActorEntity(ids=frozenset({52}))

    async def identity(names):  # type: ignore[no-untyped-def]
        return {n: (ids if n == full else ActorEntity(ambiguous=True)) for n in names if n in {short, full}}

    async def check(wanted):  # type: ignore[no-untyped-def]
        return {n: (CostarIdentity.UNKNOWN, frozenset()) for n in wanted}

    crawlers = {
        DMM: MockCrawler(_full_dmm().model_copy(update={"actors": []})),
        DB: MockCrawler(_film(actors=_f(short))),
        "avbase": MockCrawler(_film(actors=_f(full))),
        "avwiki": MockCrawler(_film(actors=_f(full))),
    }
    result = await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB]),
        rescue_sites=["avbase", "avwiki"],
        load_actor_identity=identity,
        check_costar_identity=check,
    )
    assert [a.name for a in result.metadata.actors] == [full]
    assert not [e for e in result.costars if e["name"] == short]
