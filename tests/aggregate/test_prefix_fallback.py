"""番号前缀路由的兜底放行 (台账 Q103): 其它来源全无可用结果时, 对按前缀被跳过的专属站再试一轮."""

from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from amane.aggregate import aggregate, build_graph, execute_graph
from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.db.models import Task, TaskStatus, TaskType
from amane.enums import MetadataField, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.observability import Recorder


class _Site:
    """可配置的来源: ``routed`` 为真时声明按前缀路由; ``accept`` 决定前缀是否命中."""

    def __init__(
        self,
        result: MediaMetadata | None,
        *,
        routed: bool = False,
        accept: bool = True,
        raises: FailureReason | None = None,
        enabled: bool = True,
    ):
        self._result = result
        self._routed = routed
        self._accept = accept
        self._raises = raises
        self._enabled = enabled
        self.fetched = 0

    def fallback_enabled(self) -> bool:
        return self._enabled

    def accepts(self, query: SearchQuery) -> bool:
        return self._accept

    def routes_by_prefix(self) -> bool:
        return self._routed

    async def fetch(self, query, options=None):
        self.fetched += 1
        if self._raises is not None:
            raise SourceError(self._raises)
        return self._result


def _meta(title: str, number: str = "NEW-001") -> MediaMetadata:
    return MediaMetadata(number=number, title=title)


@pytest.fixture
def recorder(tmp_path: Path) -> Iterator[Recorder]:
    """带任务记录器: 通用站的失败原因 (确定的「没有」/ 网络类) 才记得下来."""
    rec = Recorder.begin(
        tmp_path, Task(id=7, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={}), HotSettings()
    )
    try:
        yield rec
    finally:
        rec.close()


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


@pytest.mark.asyncio
async def test_mismatched_number_from_fallback_is_discarded() -> None:
    """兜底站取到的是别的片 (检索取了首条): 当空结果丢弃, 不进字段来源, 记失败."""
    giga = _Site(_meta("wrong film", number="OTHR-999"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": _Site(None), "giga": giga}), SearchQuery("NEW-001")
    )
    assert giga.fetched == 1
    assert state.fetched["giga"] is None
    assert "giga" in state.failed
    assert state.fallback_hits == []
    assert MetadataField.TITLE not in state.result.field_sources
    assert state.disputed == {}


@pytest.mark.asyncio
async def test_zero_padded_number_from_fallback_is_accepted() -> None:
    giga = _Site(_meta("padded", number="NEW-0001"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": _Site(None), "giga": giga}), SearchQuery("NEW-001")
    )
    assert state.fallback_hits == ["giga"]


@pytest.mark.asyncio
async def test_fallback_only_result_is_marked_for_review() -> None:
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    result = await aggregate(
        SearchQuery("NEW-001"),
        cast("dict", {"dmm": _Site(None), "giga": giga}),
        defaultdict(lambda: [SiteName.DMM, SiteName.GIGA]),
    )
    assert result.fallback_hits == ["giga"]
    assert [(d["site"], d["needs_review"], d["dimensions"]) for d in result.identity_disputes] == [
        ("giga", True, ["fallback_route"])
    ]


@pytest.mark.asyncio
async def test_number_without_prefix_does_not_fall_back() -> None:
    giga = _Site(_meta("x", number="123"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": _Site(None), "giga": giga}), SearchQuery("123")
    )
    assert giga.fetched == 0
    assert state.fallback_sites == []


@pytest.mark.asyncio
async def test_fallback_switch_off() -> None:
    giga = _Site(_meta("from giga"), routed=True, accept=False, enabled=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA), cast("dict", {"dmm": _Site(None), "giga": giga}), SearchQuery("NEW-001")
    )
    assert giga.fetched == 0
    assert state.fallback_sites == []
    assert [n.site for n in state.skipped_by_prefix] == ["giga"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", [FailureReason.NETWORK, FailureReason.CLOUDFLARE_CHALLENGE, FailureReason.AGE_VERIFICATION]
)
async def test_blocked_generic_sources_do_not_trigger_fallback(recorder: Recorder, reason: FailureReason) -> None:
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA),
        cast("dict", {"dmm": _Site(None, raises=reason), "giga": giga}),
        SearchQuery("NEW-001"),
    )
    assert giga.fetched == 0
    assert state.fallback_sites == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA])
async def test_definite_miss_triggers_fallback(recorder: Recorder, reason: FailureReason) -> None:
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA),
        cast("dict", {"dmm": _Site(None, raises=reason), "giga": giga}),
        SearchQuery("NEW-001"),
    )
    assert giga.fetched == 1
    assert state.fallback_hits == ["giga"]
    outcomes = {row.site: row for row in recorder.site_outcomes(include_unqueried=True)}
    assert outcomes["giga"].fallback_route is True
    assert outcomes["dmm"].fallback_route is False


@pytest.mark.asyncio
async def test_deferred_group_is_retried_too() -> None:
    giga = _Site(_meta("from giga"), routed=True, accept=False)
    state = await execute_graph(
        _graph(SiteName.DMM, SiteName.GIGA),
        cast("dict", {"dmm": _Site(None), "giga": giga}),
        SearchQuery("NEW-001"),
        deferred_sites=frozenset({SiteName.GIGA}),
    )
    assert giga.fetched == 1
    assert state.result.field_sources[MetadataField.TITLE] == "giga"


@pytest.mark.asyncio
async def test_snapshot_node_is_never_listed_as_skipped() -> None:
    giga = _Site(None, routed=True, accept=False)
    snap = {"giga": _meta("cached").model_dump()}
    state = await execute_graph(_graph(SiteName.GIGA), cast("dict", {"giga": giga}), SearchQuery("NEW-001"), snap)
    assert state.skipped_by_prefix == []
    assert state.result.title == "cached"
    assert giga.fetched == 0
