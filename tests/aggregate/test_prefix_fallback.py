"""番号前缀路由的兜底放行 (台账 Q103): 其它来源全无可用结果时, 对按前缀被跳过的专属站再试一轮."""

from collections import defaultdict
from typing import cast

import pytest

from amane.aggregate import aggregate, build_graph, execute_graph
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName


class _Site:
    """可配置的来源: ``routed`` 为真时声明按前缀路由; ``accept`` 决定前缀是否命中."""

    def __init__(self, result: MediaMetadata | None, *, routed: bool = False, accept: bool = True):
        self._result = result
        self._routed = routed
        self._accept = accept
        self.fetched = 0

    def accepts(self, query: SearchQuery) -> bool:
        return self._accept

    def routes_by_prefix(self) -> bool:
        return self._routed

    async def fetch(self, query, options=None):
        self.fetched += 1
        return self._result


def _meta(title: str) -> MediaMetadata:
    return MediaMetadata(number="NEW-001", title=title)


def _graph(*sites: SiteName):
    return build_graph(defaultdict(lambda: list(sites)), {})


@pytest.mark.asyncio
async def test_all_generic_fail_then_skipped_site_is_tried() -> None:
    generic = _Site(None)
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": generic, "giga": giga}), SearchQuery("NEW-001")
    )
    assert giga.fetched == 1
    assert state.result.field_sources[MetadataField.TITLE] == "giga"
    assert state.skipped_by_prefix and state.fallback_sites == ["giga"]
    assert "giga" in state.sites_queried
    assert state.failed == ["dmm"]


@pytest.mark.asyncio
async def test_generic_success_does_not_trigger_fallback() -> None:
    generic = _Site(_meta("from dmm"))
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": generic, "giga": giga}), SearchQuery("NEW-001")
    )
    assert giga.fetched == 0
    assert state.fallback_sites == []
    assert [n.site for n in state.skipped_by_prefix] == ["giga"]
    assert state.result.field_sources[MetadataField.TITLE] == "dmm"


@pytest.mark.asyncio
async def test_fallback_site_that_also_fails_is_recorded_failed() -> None:
    generic = _Site(None)
    giga = _Site(None, routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": generic, "giga": giga}), SearchQuery("NEW-001")
    )
    assert giga.fetched == 1  # 只放行一轮, 不重复
    assert set(state.failed) == {"dmm", "giga"}
    assert state.fallback_sites == ["giga"]


@pytest.mark.asyncio
async def test_only_prefix_routed_sources_are_retried() -> None:
    """按别的条件跳过的来源 (没有 routes_by_prefix, 如官网集群) 不在兜底之列."""

    class Other:
        fetched = 0

        def accepts(self, query):
            return False

        async def fetch(self, query, options=None):
            self.fetched += 1
            return _meta("other")

    other = Other()
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.OFFICIAL),
        cast("dict", {"dmm": _Site(None), "official": other}),
        SearchQuery("X-1"),
    )
    assert other.fetched == 0
    assert state.skipped_by_prefix == []


@pytest.mark.asyncio
async def test_matching_prefix_site_is_not_a_fallback() -> None:
    """前缀命中的专属站在第一轮就查了, 失败后不会再放行第二次."""
    giga = _Site(None, routed=True, accept=True)
    state = await execute_graph(_graph(SiteName.GIGA), cast("dict", {"giga": giga}), SearchQuery("MIDE-1"))
    assert giga.fetched == 1
    assert state.fallback_sites == []


@pytest.mark.asyncio
async def test_aggregate_result_reports_routing_counts() -> None:
    generic = _Site(None)
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    fp = defaultdict(lambda: [SiteName.DMM, SiteName.GIGA])
    result = await aggregate(SearchQuery("NEW-001"), cast("dict", {"dmm": generic, "giga": giga}), fp)
    assert result.skipped_by_prefix == ["giga"]
    assert result.fallback_sites == ["giga"]
    assert result.metadata.title == "from giga"
