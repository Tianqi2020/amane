"""点名重刮 (``fresh_sites``) 的站: 请求成功才换掉旧快照, 请求失败退回旧快照 (记 stale_fallback), 不让这个站整票缺席."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate, fresh_sites
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import _full_metadata

SITE = "kx"
OTHER = "ky"


class _Crawler:
    def __init__(self, title: str | None = None, error: bool = False) -> None:
        self.title, self.error, self.calls = title, error, 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata:
        self.calls += 1
        if self.error:
            raise SourceError(FailureReason.TIMEOUT)
        return _full_metadata(number=query.number, title=self.title or "new")


def _old(title: str = "old", **extra: Any) -> dict[str, Any]:
    return {**_full_metadata(number="X", title=title).model_dump(), **extra}


async def _run(crawler: _Crawler, snapshot: dict[str, Any], *, fresh: bool = True):
    with fresh_sites((SITE,) if fresh else ()):
        return await aggregate(SearchQuery("X"), {SITE: crawler}, defaultdict(lambda: [SITE]), cache={SITE: snapshot})


@pytest.mark.asyncio
async def test_failed_refresh_falls_back_to_the_old_snapshot() -> None:
    crawler = _Crawler(error=True)
    result = await _run(crawler, _old("old"))
    assert crawler.calls == 1
    assert result.metadata.title == "old"
    assert SITE in result.stale_fallback_sites  # 库里保留旧快照并打失败标记 (带时间与原因)


@pytest.mark.asyncio
async def test_successful_refresh_replaces_the_old_snapshot() -> None:
    crawler = _Crawler(title="new")
    result = await _run(crawler, _old("old"))
    assert result.metadata.title == "new"
    assert SITE not in result.stale_fallback_sites


@pytest.mark.asyncio
async def test_without_fresh_sites_a_good_cache_is_still_reused_without_a_request() -> None:
    crawler = _Crawler(title="new")
    result = await _run(crawler, _old("old"), fresh=False)
    assert crawler.calls == 0 and result.metadata.title == "old"


@pytest.mark.asyncio
async def test_old_snapshot_judged_another_film_is_not_used_as_fallback() -> None:
    """旧快照带 ``_identity`` (被判成别的片): 照现有规则, 重新请求失败也不退回."""
    mark = {"state": "excluded", "at": "2026-12-12T00:00:00+00:00", "details": {}}
    result = await _run(_Crawler(error=True), _old("other film", _identity=mark))
    assert result.metadata.title in (None, "") and SITE not in result.stale_fallback_sites


@pytest.mark.asyncio
async def test_stale_fallback_snapshot_ranks_after_freshly_fetched_sources_in_field_selection() -> None:
    """退回的旧快照排在同字段新取到的来源之后: 链上它在前也不压过新的; 只有没有新来源给值时才用它."""
    old = _old("old title", runtime=None)
    new = _Crawler(title="new title")
    with fresh_sites((SITE,)):
        result = await aggregate(
            SearchQuery("X"),
            {SITE: _Crawler(error=True), OTHER: new},
            defaultdict(lambda: [SITE, OTHER]),
            cache={SITE: old},
        )
    assert SITE in result.stale_fallback_sites
    assert result.metadata.title == "new title" and result.field_sources["title"] == OTHER
    # 没有新来源时旧快照照常供值
    with fresh_sites((SITE,)):
        only = await aggregate(
            SearchQuery("X"), {SITE: _Crawler(error=True)}, defaultdict(lambda: [SITE]), cache={SITE: old}
        )
    assert only.metadata.title == "old title"
