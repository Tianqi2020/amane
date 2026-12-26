"""(fork) 共演缺口触发的第三段少走一次 (台账 Q212): 官方名单齐全不触发、只问能给完整演员表的站、两站一致即停."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.aggregate.costar_gate import (
    COMPLETE_CAST_SITES,
    agreeing_lists,
    batches,
    official_cast_settled,
    two_lists_agree,
    weakly_supported,
)
from amane.crawlers.models import FilmActor, SearchQuery
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, SGW, A, B, C, _dmm, _f, _full_dmm, _names
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, NUMBER, _film, _priority

AVW, MNF = "avwiki", "minnano_film"
JTR = "javtrailers"


def _male(name: str) -> FilmActor:
    return FilmActor(name=name, gender=ActorGender.MALE)


@pytest.mark.parametrize(
    ("front", "current", "expected"),
    [
        pytest.param([("dmm", _f(A, B))], _f(A, B), False, id="只有官方名单: 没有第二个站点组印证"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A, B))], _f(A, B), True, id="官方与另一组人数成员一致"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(B, A))], _f(A, B), True, id="成员一致与顺序无关"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A, C))], _f(A, B), False, id="人数同但成员不同"),
        pytest.param([("dmm", _f(A, B)), ("r18dev", _f(A, B))], _f(A, B), False, id="dmm 与 r18dev 同源不算两组"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A, B, C))], _f(A, B), False, id="别的站多出一人"),
        pytest.param([("javdb", _f(A, B))], _f(A, B), False, id="没有官方来源"),
        pytest.param([("dmm", _f(A, B)), ("local_nfo", _f(A, B, C))], _f(A, B), False, id="旧 NFO 不算来源也不算印证"),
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
    agreed = agreeing_lists(lists, _f(A, B), {})
    assert (agreed is not None) is expected
    assert agreed is None or len(agreed[0]) == len(agreed[1]) > 0


@pytest.mark.parametrize(
    ("front", "current", "expected"),
    [
        pytest.param([("javdb", _f(A)), ("javbus", _f(A, B))], _f(A, B), True, id="有人只有一个站点组"),
        pytest.param([("javdb", _f(A, B)), ("javbus", _f(A, B))], _f(A, B), False, id="每人都有两组"),
        pytest.param([("javdb", _f(A)), ("javbus", _f(A))], _f(A), False, id="名单只有一人"),
        pytest.param([("dmm", _f(A, B)), ("javdb", _f(A))], _f(A, B), False, id="有官方名单"),
        pytest.param([("javdb", _f(A)), ("javbus", _f(A))], [*_f(A), _male("男優甲")], False, id="男优不计"),
        pytest.param(
            [("javdb", _f(A)), ("local_nfo", _f(A, B)), ("javbus", _f(A, B))], _f(A, B), True, id="旧 NFO 不算"
        ),
    ],
)
def test_weakly_supported(front: list[tuple[str, list[FilmActor]]], current: list[FilmActor], expected: bool) -> None:
    assert weakly_supported(front, current, {}) is expected


def test_batches_and_complete_cast_sites() -> None:
    assert batches([1, 2, 3, 4, 5]) == [[1, 2], [3, 4], [5]]
    assert batches([]) == []
    assert {"sougouwiki_film", "avbase", "avwiki", "minnano_film"} <= COMPLETE_CAST_SITES
    assert not COMPLETE_CAST_SITES & {"javtrailers", "surugaya", "wayback_dmm", "wayback_official"}


def _report(result) -> dict[str, tuple[str, str | None]]:
    return {r["site"]: (r["status"], r["reason"]) for r in result.rescue_report}


async def _run(crawlers: dict, rescue: list[str], *, narrow: bool = True, **kw: object):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS]),
        rescue_sites=rescue,
        costar_narrow=narrow,
        **kw,  # type: ignore[arg-type]
    )


class TestEngine:
    @pytest.mark.asyncio
    async def test_a_name_backed_by_one_group_only_asks_the_full_cast_sites(self) -> None:
        """两个独立站点组都有名单, 但有人只有一组列了、又没有官方名单: 可能漏人, 请完整演员表的站核一次."""
        avb = MockCrawler(_film(actors=_f(A, B, C)))
        sgw = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_full_dmm().model_copy(update={"actors": _f(A, B)})),
            BUS: MockCrawler(_film(actors=_f(A))),
            AVB: avb,
            SGW: sgw,
        }

        async def profiled(ids_by_name):
            return {n: ("profiled", frozenset()) for n in ids_by_name}

        result = await _run(crawlers, [AVB, SGW], check_costar_identity=profiled)
        assert len(avb.fetch_calls) == len(sgw.fetch_calls) == 1
        assert _names(result) == [A, B, C]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("narrow", [True, False])
    async def test_settled_official_list_does_not_trigger_the_third_phase(self, narrow: bool) -> None:
        """DMM 名单与另一个独立站人数成员一致: 两个独立站点组一致, 没有缺口, 不请求兜底站 (收窄开关与否都一样)."""
        avb = MockCrawler(_film(actors=_f(A, B)))
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B))),
            BUS: MockCrawler(None),
            AVB: avb,
        }
        result = await _run(crawlers, [AVB], narrow=narrow)
        assert not avb.fetch_calls
        assert _names(result) == [A, B]

    @pytest.mark.asyncio
    async def test_official_list_alone_still_asks_and_adds_a_profiled_costar(self) -> None:
        """官方 2 人、没有第二个独立站点组: 不算齐全, 请求 avbase; 多出的人在演员库有资料就补入 (官方没列不算反证)."""
        avb = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(None), BUS: MockCrawler(None), AVB: avb}

        async def profiled(ids_by_name):
            return {n: ("profiled", frozenset()) for n in ids_by_name}

        result = await _run(crawlers, [AVB], check_costar_identity=profiled)
        assert len(avb.fetch_calls) == 1
        assert _names(result) == [A, B, C]

    @pytest.mark.asyncio
    async def test_unprofiled_extra_is_not_added(self) -> None:
        """身份核对给 unknown (资料站列了作品却没有本片等) 时不补, 只记待审."""
        avb = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(None), BUS: MockCrawler(None), AVB: avb}

        async def unknown(ids_by_name):
            return {n: ("unknown", frozenset()) for n in ids_by_name}

        result = await _run(crawlers, [AVB], check_costar_identity=unknown)
        assert _names(result) == [A, B]

    @pytest.mark.asyncio
    async def test_cached_full_cast_snapshot_bypasses_the_narrowing_without_network(self) -> None:
        """官方与另一组都是 2 人且一致, 但 avbase 已有 3 人的缓存快照: 用缓存补入, 不联网请求; 没缓存的站不请求."""
        avb = MockCrawler(_film(actors=_f(A, B, C)))
        sgw = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B))),
            BUS: MockCrawler(None),
            AVB: avb,
            SGW: sgw,
        }

        async def profiled(ids_by_name):
            return {n: ("profiled", frozenset()) for n in ids_by_name}

        cached = _film(actors=_f(A, B, C)).model_dump()
        from amane.aggregate import frozen_snapshots

        with frozen_snapshots({AVB: cached}):
            result = await aggregate(
                SearchQuery(NUMBER),
                crawlers,
                _priority([DMM, DB, BUS]),
                rescue_sites=[AVB, SGW],
                cache={AVB: cached},
                check_costar_identity=profiled,
            )
        assert not sgw.fetch_calls
        assert _names(result) == [A, B, C]
        assert _report(result)[SGW][0] == "skipped"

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
        assert result.agreed_cast == [[A, B, C], [A, B, C]]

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


_NOT_FETCHED = {"at": "2026-12-20T00:00:00+00:00", "reason": "not_fetched"}
_EXCLUDED = {"state": "excluded", "at": "2026-12-20T00:00:00+00:00", "details": {}}


def _stored(*names: str, stale: dict | None = _NOT_FETCHED, identity: dict | None = None) -> dict:
    snap = _film(actors=_f(*names)).model_dump()
    if stale is not None:
        snap["_stale"] = stale
    if identity is not None:
        snap["_identity"] = identity
    return snap


class TestStoredSnapshotGap:
    """(fork) 前两段一致 (没有官方来源, 不算官方名单齐全) 时, 第三段站点库里的快照列了名单外的人也算共演缺口, 只请有快照的站核一次."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cache", "names", "asked"),
        [
            pytest.param({}, [A, B], set(), id="库里没有快照: 不请求"),
            pytest.param(
                {AVB: _stored(A, B, C), SGW: _stored(A, B, C)},
                [A, B, C],
                {AVB, SGW},
                id="两站快照 (没查) 列了: 核后补入",
            ),
            pytest.param(
                {AVB: _stored(A, B, C, stale=None), SGW: _stored(A, B)},
                [A, B, C],
                {AVB, SGW},
                id="一站列了: 按单源补入规则判 (演员库有资料就补)",
            ),
            pytest.param({AVB: _stored(A, B), SGW: _stored(B, A)}, [A, B], set(), id="快照与名单一致: 不请求"),
            pytest.param(
                {AVB: _stored(A, B, C, identity=_EXCLUDED), SGW: _stored(A, B, C, stale={"reason": "ambiguous"})},
                [A, B],
                set(),
                id="另一部片 / 同号分不清的快照不算",
            ),
        ],
    )
    async def test_stored_cast_triggers_the_check(self, cache: dict, names: list[str], asked: set[str]) -> None:
        fetched = {AVB: _film(actors=_f(A, B, C)), SGW: _film(actors=_f(A, B, C))}
        if SGW in cache and len(cache[SGW]["actors"]) == 2:
            fetched[SGW] = _film(actors=_f(A, B))
        rescue = {site: MockCrawler(data) for site, data in fetched.items()}
        avw = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {
            DMM: MockCrawler(_dmm()),  # DMM 什么都有 (不因别的字段触发第三段) 但没列演员: 没有官方名单
            DB: MockCrawler(_film(actors=_f(A, B))),
            BUS: MockCrawler(_film(actors=_f(A, B))),
            **rescue,
            AVW: avw,
        }

        async def profiled(ids_by_name):
            return {n: ("profiled", frozenset()) for n in ids_by_name}

        result = await _run(crawlers, [AVB, SGW, AVW], cache=cache, check_costar_identity=profiled)
        assert _names(result) == names
        requested = {site for site, crawler in rescue.items() if crawler.fetch_calls}
        assert requested <= asked
        assert not avw.fetch_calls  # 没快照的站不联网
        if asked:
            assert result.rescue_report, "第三段因共演缺口触发"
