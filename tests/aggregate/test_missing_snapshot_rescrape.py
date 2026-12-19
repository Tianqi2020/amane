"""离线重算: 缓存里缺权威站快照、而已有的站都证明不了文件的版本 (片长差很远) 时, 缺快照的站记成「需要定向重刮」 (ABW-265 形状)."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, cache_only_sites, frozen_snapshots, rejudge_identity_marks
from amane.aggregate.identity import FileWitness
from amane.aggregate.same_number_consensus import (
    current_refetch_deferred,
    refetch_deferred_scope,
    unproven_missing_sites,
)
from amane.crawlers.models import FileDuration, SearchQuery
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_same_number_cross_site import NEW, NUMBER, _fd, _film


def test_rule_needs_a_file_duration_and_some_runtime_far_from_it() -> None:
    fd = FileDuration(154.8 * 60, 15.0, 10.0)
    assert unproven_missing_sites(fd, [140, 140], ["mgstage"]) == ["mgstage"]
    assert unproven_missing_sites(fd, [140, 152], ["mgstage"]) == []  # 有站的片长与文件只差 3 分钟: 已能证明
    assert unproven_missing_sites(fd, [None, 0], ["mgstage"]) == []  # 缓存里一个片长都没有: 不在这里判
    assert unproven_missing_sites(None, [140], ["mgstage"]) == []
    assert unproven_missing_sites(fd, [140], []) == []


async def _offline(minutes: float, snapshot_sites: dict[str, int]) -> dict[str, list[str]]:
    stored_sites = {s: MockCrawler(_film(2024, rt, *NEW, s)) for s, rt in snapshot_sites.items()}
    first = await aggregate(
        SearchQuery(NUMBER, file_duration=_fd(minutes)),
        stored_sites,
        defaultdict(lambda: list(stored_sites)),
        witness=FileWitness(file_duration=_fd(minutes)),
    )
    stored = {**first.raw, **first.identity_raw}
    sites = {**stored_sites, "mgstage": MockCrawler(_film(2024, 155, *NEW, "mgstage"))}
    order = list(sites)
    with (
        refetch_deferred_scope(),
        cache_only_sites(list(sites)),
        frozen_snapshots(stored),
        rejudge_identity_marks(True),
    ):
        await aggregate(
            SearchQuery(NUMBER, file_duration=_fd(minutes)),
            sites,
            defaultdict(lambda: order),
            cache=stored,
            witness=FileWitness(file_duration=_fd(minutes)),
        )
        deferred = current_refetch_deferred()
    assert sites["mgstage"].fetch_calls == []  # 离线: 不联网
    return deferred


@pytest.mark.asyncio
async def test_missing_mgstage_snapshot_is_flagged_when_nothing_proves_the_file() -> None:
    deferred = await _offline(154.8, {"dmm": 140, "javbus": 140})
    assert set(deferred) == {"mgstage"}


@pytest.mark.asyncio
async def test_not_flagged_when_a_cached_site_already_proves_the_file() -> None:
    assert await _offline(140.5, {"dmm": 140, "javbus": 140}) == {}


@pytest.mark.asyncio
async def test_legacy_nfo_runtime_does_not_count_as_proving_the_file() -> None:
    """旧 NFO 的片长恰与文件吻合也不算「有站证明了文件」: 网上来源都对不上时, 缺快照的站照样记待重刮."""
    deferred = await _offline(154.8, {"dmm": 140, "javbus": 140, "local_nfo": 155})
    assert set(deferred) == {"mgstage"}
