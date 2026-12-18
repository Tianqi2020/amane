"""(fork) 按指定网址刮削: 指定的站直接取那一页、快照复用规则、身份核对不处置指定的站."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.identity import SiteExclusion
from amane.aggregate.pinned import (
    PINNED_BASIS,
    fetch_pinned,
    pinned_cache_plan,
    pinned_url,
    pinned_urls,
    protect_pinned,
    snapshot_is_pinned_page,
)
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler, _full_metadata
from tests.aggregate.test_engine_identity import BUS, DMM, OFF, _midv

PIN = "https://www.javbus.com/MIDV-023"


class _PinCrawler(MockCrawler):
    """支持直接取页的来源: 记下取了哪个网址; 搜索也记一笔, 以便断言没搜索."""

    def __init__(self, result: MediaMetadata | None) -> None:
        super().__init__(result)
        self.pinned_calls: list[str] = []

    async def fetch_pinned(self, url: str, options: Any = None) -> MediaMetadata | None:
        self.pinned_calls.append(url)
        return self._result


def _ex(site: str) -> SiteExclusion:
    return SiteExclusion(
        site=site, main_sites=[DMM], conflicts_with=[DMM], dimensions=["title"], comparisons={}, differences=[]
    )


@pytest.mark.parametrize(
    ("stored", "url", "expected"),
    [
        (PIN, PIN, True),
        (PIN + "?i3_ord=2", PIN, True),  # 搜索名次一类跟踪参数不算不同页
        ("https://www.javbus.com/MIDV-023-2", PIN, False),
        (None, PIN, False),
        ("", PIN, False),
    ],
)
def test_snapshot_is_pinned_page(stored: str | None, url: str, expected: bool) -> None:
    assert snapshot_is_pinned_page({"source_url": stored}, url) is expected


@pytest.mark.parametrize(
    ("snapshot", "keep", "retry"),
    [
        ({"source_url": PIN}, True, False),  # 就是这一页: 照常当缓存
        ({"source_url": "https://www.javbus.com/OTHER"}, True, True),  # 别的页: 先请求, 请求不到才退回
        ({"source_url": None}, True, True),
        # 被判为另一部片 / 身份待审的快照: 既不复用也不退回, 指定之后要重新核对
        ({"source_url": PIN, "_identity": {"state": "excluded", "at": "2026-12-12T00:00:00+00:00"}}, False, False),
        (
            {"source_url": "https://x/y", "_identity": {"state": "held", "at": "2026-12-12T00:00:00+00:00"}},
            False,
            False,
        ),
    ],
)
def test_pinned_cache_plan(snapshot: dict[str, Any], keep: bool, retry: bool) -> None:
    plan, retry_first = pinned_cache_plan(snapshot, PIN)
    assert (plan is not None) is keep
    assert retry_first is retry


@pytest.mark.parametrize(("site", "expected"), [(BUS, PIN), (f"{BUS}:ja", PIN), (DMM, None), ("", None)])
def test_pinned_url_ignores_language_suffix(site: str, expected: str | None) -> None:
    with pinned_urls({BUS: PIN}):
        assert pinned_url(site) == expected
    assert pinned_url(BUS) is None  # 离开作用域就没有指定


def test_protect_pinned_turns_exclusions_into_review_hints() -> None:
    found = {BUS: _ex(BUS), "javdb": _ex("javdb")}
    held = {"jav321": _ex("jav321")}
    disputed: dict[str, SiteExclusion] = {}
    demoted = {f"{BUS}:ja": _ex(BUS), DMM: _ex(DMM)}
    with pinned_urls({BUS: PIN, "jav321": "https://jav321.com/v/x"}):
        protect_pinned(found, held, disputed, (demoted,))
    assert set(found) == {"javdb"}  # 没指定的照常排除
    assert held == {}
    assert set(disputed) == {BUS, "jav321"}
    assert all(ex.needs_review and ex.basis == PINNED_BASIS for ex in disputed.values())
    assert set(demoted) == {DMM}


def test_protect_pinned_without_pins_changes_nothing() -> None:
    found, held, disputed = {BUS: _ex(BUS)}, {}, {}
    protect_pinned(found, held, disputed)
    assert set(found) == {BUS} and disputed == {}


@pytest.mark.asyncio
async def test_fetch_pinned_falls_back_to_search_for_sources_without_page_fetch() -> None:
    meta = _full_metadata(number="X")
    plain, direct = MockCrawler(meta), _PinCrawler(meta)
    assert await fetch_pinned(plain, PIN, SearchQuery("X"), None) is meta
    assert plain.fetch_calls == ["X"]
    assert await fetch_pinned(direct, PIN, SearchQuery("X"), None) is meta
    assert direct.pinned_calls == [PIN] and direct.fetch_calls == []


class TestEngine:
    @pytest.mark.asyncio
    async def test_pinned_site_is_fetched_directly_and_not_excluded(self) -> None:
        """javbus 给的是另一部片, 两个权威站本会把它确定排除; 用户指定了它的页: 不排除, 改记存疑由用户复核."""
        data = _midv()
        crawlers = {BUS: _PinCrawler(data[BUS]), DMM: MockCrawler(data[DMM]), OFF: MockCrawler(data[OFF])}
        with pinned_urls({BUS: PIN}):
            result = await aggregate(SearchQuery("MIDV-023"), crawlers, defaultdict(lambda: [BUS, DMM, OFF]))
        assert crawlers[BUS].pinned_calls == [PIN] and crawlers[BUS].fetch_calls == []
        assert result.excluded_sources == []
        (dispute,) = [item for item in result.identity_disputes if item["site"] == BUS]
        assert dispute["needs_review"] is True and dispute["basis"] == PINNED_BASIS
        assert BUS in result.raw

    @pytest.mark.asyncio
    async def test_without_pin_the_same_site_is_excluded(self) -> None:
        """对照: 不指定时照现行规则排除 (证明上面的不排除来自指定)."""
        data = _midv()
        crawlers = {BUS: _PinCrawler(data[BUS]), DMM: MockCrawler(data[DMM]), OFF: MockCrawler(data[OFF])}
        result = await aggregate(SearchQuery("MIDV-023"), crawlers, defaultdict(lambda: [BUS, DMM, OFF]))
        assert {item["site"] for item in result.excluded_sources} == {BUS}
        assert crawlers[BUS].pinned_calls == [] and crawlers[BUS].fetch_calls == ["MIDV-023"]

    @pytest.mark.parametrize(("stored_url", "fetched"), [(PIN, False), ("https://www.javbus.com/OTHER", True)])
    @pytest.mark.asyncio
    async def test_snapshot_of_the_pinned_page_is_reused(self, stored_url: str, fetched: bool) -> None:
        meta = _full_metadata(number="X", source_url=PIN)
        crawler = _PinCrawler(meta)
        snapshot = {**_full_metadata(number="X", source_url=stored_url).model_dump()}
        with pinned_urls({BUS: PIN}):
            await aggregate(SearchQuery("X"), {BUS: crawler}, defaultdict(lambda: [BUS]), cache={BUS: snapshot})
        assert bool(crawler.pinned_calls) is fetched

    @pytest.mark.asyncio
    async def test_failed_pinned_fetch_falls_back_to_the_old_snapshot(self) -> None:
        crawler = _PinCrawler(None)
        snapshot = {**_full_metadata(number="X", source_url="https://www.javbus.com/OTHER").model_dump()}
        with pinned_urls({BUS: PIN}):
            result = await aggregate(
                SearchQuery("X"), {BUS: crawler}, defaultdict(lambda: [BUS]), cache={BUS: snapshot}
            )
        assert crawler.pinned_calls == [PIN]
        assert result.metadata.title == snapshot["title"]
