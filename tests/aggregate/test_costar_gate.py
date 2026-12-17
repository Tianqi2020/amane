"""(fork) 共演缺口触发的第三段少走一次 (台账 Q212): 官方名单齐全不触发、只问能给完整演员表的站、两站一致即停."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.aggregate.costar_gate import (
    COMPLETE_CAST_SITES,
    batches,
    official_cast_settled,
    two_lists_agree,
)
from amane.crawlers.models import FilmActor, SearchQuery
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, SGW, A, B, C, _dmm, _f, _names
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, NUMBER, _film, _priority

AVW, MNF = "avwiki", "minnano_film"
JTR = "javtrailers"


def _male(name: str) -> FilmActor:
    return FilmActor(name=name, gender=ActorGender.MALE)


@pytest.mark.parametrize(
    ("front", "current", "expected"),
    [
        pytest.param([("dmm", _f(A, B))], _f(A, B), True, id="只有官方名单, 与当前一致"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A, B))], _f(A, B), True, id="各站人数一致"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A, B, C))], _f(A, B), False, id="别的站多出一人"),
        pytest.param([("javdb", _f(A, B))], _f(A, B), False, id="没有官方来源"),
        pytest.param([("dmm", _f(A, B)), ("local_nfo", _f(A, B, C))], _f(A, B), True, id="旧 NFO 不算来源"),
        pytest.param([("dmm", [*_f(A, B), _male("男優甲")]), ("javdb", _f(A, B))], _f(A, B), True, id="男优不计人数"),
        pytest.param([("dmm", _f("別人甲", "別人乙"))], _f(A, B), False, id="官方名单与当前零交集 (误配)"),
        pytest.param([("dmm", [])], [], False, id="当前没有非男演员"),
    ],
)
def test_official_cast_settled(
    front: list[tuple[str, list[FilmActor]]], current: list[FilmActor], expected: bool
) -> None:
    assert official_cast_settled(front, current, {}) is expected


@pytest.mark.parametrize(
    ("lists", "expected"),
    [
        pytest.param([(AVB, _f(A, B)), (SGW, _f(B, A))], True, id="两个独立站一致 (与顺序无关)"),
        pytest.param([(AVB, _f(A, B)), (SGW, _f(A, B, C))], False, id="人数不同"),
        pytest.param([(AVB, _f(A, B)), (SGW, _f(A, C))], False, id="人不同"),
        pytest.param([(AVB, _f(A, B)), ("avbase:ja", _f(A, B))], False, id="同一站点组不算两个"),
        pytest.param([(AVB, _f(A, B))], False, id="只有一个站"),
        pytest.param([(AVB, []), (SGW, [])], False, id="都没名单"),
    ],
)
def test_two_lists_agree(lists: list[tuple[str, list[FilmActor]]], expected: bool) -> None:
    assert two_lists_agree(lists, _f(A, B), {}) is expected


def test_batches_and_complete_cast_sites() -> None:
    assert batches([1, 2, 3, 4, 5]) == [[1, 2], [3, 4], [5]]
    assert batches([]) == []
    assert {"sougouwiki_film", "avbase", "avwiki", "minnano_film"} <= COMPLETE_CAST_SITES
    assert not COMPLETE_CAST_SITES & {"javtrailers", "surugaya", "wayback_dmm", "wayback_official"}


def _report(result) -> dict[str, tuple[str, str | None]]:
    return {r["site"]: (r["status"], r["reason"]) for r in result.rescue_report}


async def _run(crawlers: dict, rescue: list[str], *, narrow: bool = True):
    return await aggregate(
        SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=rescue, costar_narrow=narrow
    )


class TestEngine:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("narrow", "asked"), [(True, 0), (False, 1)])
    async def test_settled_official_list_does_not_trigger_the_third_phase(self, narrow: bool, asked: int) -> None:
        """DMM 名单与别的站人数一致: 收窄开着不请求兜底站; 关掉 (旧行为) 只有一个站点组仍触发."""
        avb = MockCrawler(_film(actors=_f(A, B)))
        crawlers = {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(None), BUS: MockCrawler(None), AVB: avb}
        result = await _run(crawlers, [AVB], narrow=narrow)
        assert len(avb.fetch_calls) == asked
        assert _names(result) == [A, B]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("narrow", "asked"), [(True, 0), (False, 1)])
    async def test_only_full_cast_sites_are_asked_for_the_costar_gap(self, narrow: bool, asked: int) -> None:
        jtr = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(_film(actors=[A, B, C])), JTR: jtr}
        result = await _run(crawlers, [JTR], narrow=narrow)
        assert len(jtr.fetch_calls) == asked
        if narrow:
            assert _report(result)[JTR] == ("skipped", "costar_not_full_cast")

    @pytest.mark.asyncio
    async def test_two_agreeing_sites_stop_the_rest(self) -> None:
        later = {AVW: MockCrawler(_film(actors=_f(A, B, C))), MNF: MockCrawler(_film(actors=_f(A, B, C)))}
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
            **later,
        }
        result = await _run(crawlers, [AVB, SGW, AVW, MNF])
        assert _names(result) == [A, B, C]
        assert all(not c.fetch_calls for c in later.values())
        assert _report(result)[AVW] == ("skipped", "costar_agreed")

    @pytest.mark.asyncio
    async def test_agreed_batch_leaves_the_on_demand_site_unrequested(self) -> None:
        """Q219 同类: 共演名单一致而不请求后面的站时, 其中待复查的按需站只记报告 (state.fetched 不置 None), 不请求."""
        from amane.aggregate import frozen_snapshots

        old = _film(actors=_f(A, B, C)).model_dump()
        old["_identity"] = {"state": "held", "at": "2026-12-12T00:00:00+00:00", "details": {}}
        later = {AVW: MockCrawler(_film(actors=_f(A, B, C))), MNF: MockCrawler(_film(actors=_f(A, B, C)))}
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
            **later,
        }
        with frozen_snapshots({AVW: old}):
            result = await aggregate(
                SearchQuery(NUMBER),
                crawlers,
                _priority([DMM, DB, BUS]),
                rescue_sites=[AVB, SGW, AVW, MNF],
                on_demand_sites=frozenset({AVW}),
                cache={AVW: old},
            )
        assert _report(result)[AVW] == ("skipped", "costar_agreed")
        assert not later[AVW].fetch_calls

    @pytest.mark.asyncio
    async def test_disagreeing_first_pair_asks_the_next_batch(self) -> None:
        later = {AVW: MockCrawler(_film(actors=_f(A, B, C))), MNF: MockCrawler(_film(actors=_f(A, B, C)))}
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B))),  # 与 avbase 不一致
            **later,
        }
        result = await _run(crawlers, [AVB, SGW, AVW, MNF])
        assert all(len(c.fetch_calls) == 1 for c in later.values())
        assert _names(result) == [A, B, C]

    @pytest.mark.asyncio
    async def test_narrow_off_asks_everything_like_before(self) -> None:
        later = {AVW: MockCrawler(_film(actors=_f(A, B, C))), MNF: MockCrawler(_film(actors=_f(A, B, C)))}
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
            **later,
        }
        await _run(crawlers, [AVB, SGW, AVW, MNF], narrow=False)
        assert all(len(c.fetch_calls) == 1 for c in later.values())
