"""``cache_only_sites``: 只补抓某个站时, 其余站只用库里的快照、不发请求."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, cache_only_sites, execute_graph
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import SiteName

DB, DMM = SiteName.JAVDB, SiteName.DMM
K1, K2 = str(DB), str(DMM)


class _Crawler:
    def __init__(self, title: str) -> None:
        self.title = title
        self.calls = 0

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        return MediaMetadata(number="X", title=self.title)


@pytest.mark.asyncio
async def test_only_target_site_requests_others_use_cache_or_stay_silent() -> None:
    graph = build_graph(defaultdict(lambda: [DMM, DB]), {})
    target, other = _Crawler("Live-javdb"), _Crawler("Live-dmm")
    cached = MediaMetadata(number="X", title="Cached-dmm").model_dump()
    with cache_only_sites([K2]):
        state = await execute_graph(graph, {K1: target, K2: other}, SearchQuery("X"), db_cache={"dmm": cached})
    assert (target.calls, other.calls) == (1, 0)
    assert state.result.title == "Cached-dmm"  # 其余站的缓存照常参与聚合


@pytest.mark.asyncio
async def test_other_site_without_snapshot_is_not_requested_nor_failed() -> None:
    graph = build_graph(defaultdict(lambda: [DMM, DB]), {})
    target, other = _Crawler("Live-javdb"), _Crawler("Live-dmm")
    with cache_only_sites([K2]):
        state = await execute_graph(graph, {K1: target, K2: other}, SearchQuery("X"))
    assert (target.calls, other.calls) == (1, 0)
    assert K2 not in state.failed
    assert state.result.title == "Live-javdb"


@pytest.mark.asyncio
async def test_scope_ends_with_block() -> None:
    graph = build_graph(defaultdict(lambda: [DB]), {})
    crawler = _Crawler("Live")
    with cache_only_sites([K1]):
        pass
    await execute_graph(graph, {K1: crawler}, SearchQuery("X"))
    assert crawler.calls == 1
