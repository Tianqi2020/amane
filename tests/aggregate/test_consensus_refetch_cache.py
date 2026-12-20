"""(fork) 同号多部片一致性重取: 缓存刮削不再重复请求、重取去掉输家站的库内商品偏好、定向重刮第一次请求就带线索 (ABF-083 形状)."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, cache_only_sites, fresh_sites, frozen_snapshots, rejudge_identity_marks
from amane.aggregate.identity import FileWitness
from amane.aggregate.same_number_cache import same_number_states
from amane.aggregate.same_number_consensus import (
    current_refetch_deferred,
    current_refetch_hints,
    hint_from_dict,
    refetch_deferred_scope,
)
from amane.aggregate.stale import CONSENSUS_MARK
from amane.crawlers.models import SearchQuery
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_same_number_cross_site import (
    NEW,
    NUMBER,
    OLD,
    PickingCrawler,
    _abf083_sites,
    _fd,
    _film,
)


async def _run(sites, cache=None, *, preferred_ids=None):
    order = list(sites)
    return await aggregate(
        SearchQuery(NUMBER, file_duration=_fd(153.3), preferred_ids=preferred_ids),
        sites,
        defaultdict(lambda: order),
        cache=cache,
        witness=FileWitness(file_duration=_fd(153.3)),
    )


def _calls(sites) -> dict[str, int]:
    return {s: len(c.fetch_calls) for s, c in sites.items()}


def _reset(sites) -> None:
    for c in sites.values():
        c.fetch_calls = []
        if hasattr(c, "queries"):
            c.queries = []


@pytest.mark.asyncio
async def test_cached_reruns_do_not_request_again_once_the_consensus_was_applied() -> None:
    """第二、三次缓存刮削: 输家站 (javlibrary) 与重取过的站 (dmm / r18dev) 都不再发请求."""
    sites = _abf083_sites()
    cache = None
    for run in range(3):
        _reset(sites)
        result = await _run(sites, cache)
        cache = {**result.raw, **result.identity_raw}
        assert result.metadata.release == "2024-03-08"
        if run:
            assert all(n == 0 for n in _calls(sites).values()), _calls(sites)
            assert all(not c.queries for c in sites.values() if hasattr(c, "queries"))
    assert cache is not None
    assert cache["javlibrary"][CONSENSUS_MARK]["winner"]


@pytest.mark.asyncio
async def test_refetch_that_stays_wrong_is_recorded_and_not_repeated() -> None:
    """DMM 只有 2015 年那部: 带线索重取仍是旧片 (kept), 记下后不再重取; 权威站里它是少数 (r18dev 换成了 2024 年那部), 只搁置不供值.
    第二次胜方多了重取换过来的 r18dev, 仍是同一部片, 不再重取."""
    sites = {
        **_abf083_sites(),
        "dmm": PickingCrawler(_film(2015, 150, *OLD, "dmm"), []),
    }
    first = await _run(sites)
    assert len(sites["dmm"].queries) == 2  # 第一次 + 带线索重取
    assert first.metadata.release == "2024-03-08" and "dmm" not in first.metadata.field_sources.values()
    cache = {**first.raw, **first.identity_raw}
    assert cache["dmm"][CONSENSUS_MARK]["result"] == "kept"
    _reset(sites)
    await _run(sites, cache)
    assert sites["dmm"].queries == []


@pytest.mark.asyncio
async def test_refetch_drops_the_losers_verified_product_preference() -> None:
    """库内已核实商品 (preferred_ids) 指向选错的那部片: 重取时不带输家站的偏好, 别的站的偏好保留."""
    sites = _abf083_sites()
    await _run(sites, preferred_ids={"dmm": "old-cid", "r18dev": "old-cid", "mgstage": "keep-me"})
    refetch = sites["dmm"].queries[-1]
    assert refetch.hint is not None and refetch.hint.decisive
    assert refetch.preferred_ids == {"mgstage": "keep-me"}
    assert sites["dmm"].queries[0].preferred_ids is not None and "dmm" in sites["dmm"].queries[0].preferred_ids


@pytest.mark.asyncio
async def test_offline_records_the_winner_hint_and_rescrape_requests_once_with_it() -> None:
    """离线重算记下胜出那部片的线索; 定向重刮 (fresh_sites + 线索) 点名站第一次请求就带它, 不再取错后重取."""
    first = await _run(
        {
            **{s: MockCrawler(_film(2015, 150, *OLD, s)) for s in ("dmm", "r18dev", "javlibrary")},
            **{s: MockCrawler(_film(2024, 150, *NEW, s)) for s in ("mgstage", "javbus", "javdb")},
            "prestige": MockCrawler(_film(2024, 120, *NEW, "prestige")),
        },
    )
    stored = {**first.raw, **first.identity_raw}
    sites = _abf083_sites()
    order = list(sites)
    with (
        refetch_deferred_scope(),
        cache_only_sites(list(sites)),
        frozen_snapshots(stored),
        rejudge_identity_marks(True),
    ):
        await aggregate(
            SearchQuery(NUMBER, file_duration=_fd(153.3)),
            sites,
            defaultdict(lambda: order),
            cache=stored,
            witness=FileWitness(file_duration=_fd(153.3)),
        )
        deferred, hints = current_refetch_deferred(), current_refetch_hints()
    assert set(deferred) == {"dmm", "r18dev"} and hints["dmm"]["year"] == 2024
    states = same_number_states({"dmm": {}}, [], deferred, hints)
    assert states["dmm"]["hint"]["year"] == 2024

    # 定向重刮: 点名 dmm / r18dev, 其余站读缓存
    _reset(sites)
    hint = hint_from_dict(hints["dmm"])
    assert hint is not None and hint.decisive
    with fresh_sites(["dmm", "r18dev"], hint), frozen_snapshots(stored):
        result = await aggregate(
            SearchQuery(NUMBER, file_duration=_fd(153.3), preferred_ids={"dmm": "old-cid"}),
            sites,
            defaultdict(lambda: order),
            cache={k: v for k, v in stored.items() if k not in ("dmm", "r18dev")},
            witness=FileWitness(file_duration=_fd(153.3)),
        )
    assert result.metadata.release == "2024-03-08"
    for site in ("dmm", "r18dev"):
        queries = sites[site].queries
        assert len(queries) == 1, queries  # 第一次请求就是对的, 没有第二次
        assert queries[0].hint is not None and queries[0].hint.decisive
    assert sites["dmm"].queries[0].preferred_ids is None
