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
