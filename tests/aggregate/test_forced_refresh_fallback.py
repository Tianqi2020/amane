"""(Q594) 强制刷新 (没带缓存) 时某站请求失败: 退回库里它自己的旧快照, 记 stale_fallback."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate, frozen_snapshots
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.test_engine import FailingCrawler, MockCrawler


async def _refresh(crawlers, stored):
    with frozen_snapshots(stored):
        return await aggregate(SearchQuery("ABC-001"), crawlers, defaultdict(lambda: list(crawlers)), cache=None)


@pytest.mark.asyncio
async def test_failed_site_falls_back_to_its_own_snapshot() -> None:
    stored = {"dmm": {"number": "ABC-001", "title": "old dmm title"}}

    result = await _refresh({"dmm": FailingCrawler()}, stored)

    assert result.metadata.title == "old dmm title"
    assert set(result.stale_fallback_sites) == {"dmm"}


@pytest.mark.asyncio
async def test_miss_does_not_fall_back() -> None:
    """明确答复没有这部片: 不是请求失败, 不退回."""
    stored = {"dmm": {"number": "ABC-001", "title": "old dmm title"}}

    result = await _refresh(
        {"dmm": MockCrawler(None), "javbus": MockCrawler(MediaMetadata(number="ABC-001", title="t"))}, stored
    )

    assert result.metadata.title == "t"
    assert not result.stale_fallback_sites
