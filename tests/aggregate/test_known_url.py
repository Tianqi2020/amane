"""引擎给声明 ``reuse_known_url`` 的来源带上旧快照记着的详情页地址 (``FetchOptions.known_url``) 的条件."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate, fresh_sites, frozen_snapshots
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.test_engine import _full_metadata

SITE = "kx"
URL = "https://kx.test/v/1"


class _KnownCrawler:
    wants_known_url = True

    def __init__(self) -> None:
        self.options: list[Any] = []

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata:
        self.options.append(options)
        return _full_metadata(number=query.number)


def _snapshot(**extra: Any) -> dict[str, Any]:
    return {**_full_metadata(number="X", source_url=URL).model_dump(), **extra}


async def _run(snapshot: dict[str, Any], *, fresh: tuple[str, ...] = ()) -> _KnownCrawler:
    crawler = _KnownCrawler()
    with frozen_snapshots({SITE: snapshot}), fresh_sites(fresh):
        await aggregate(SearchQuery("X"), {SITE: crawler}, defaultdict(lambda: [SITE]))
    return crawler


@pytest.mark.asyncio
async def test_old_snapshot_url_and_present_key_fields_are_handed_to_the_crawler() -> None:
    crawler = await _run(_snapshot())
    (options,) = crawler.options
    assert options.known_url == URL
    assert set(options.known_fields) <= {"title", "actors", "studio"} and "title" in options.known_fields


@pytest.mark.asyncio
async def test_fresh_sites_do_not_reuse_the_old_address() -> None:
    """点名重刮的站: 旧地址可能就是要纠正的错, 老老实实搜索."""
    crawler = await _run(_snapshot(), fresh=(SITE,))
    assert crawler.options[0] is None or crawler.options[0].known_url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["disputed", "demoted", "excluded", "held"])
async def test_snapshots_the_identity_check_doubts_do_not_lend_their_address(state: str) -> None:
    crawler = await _run(_snapshot(_identity={"state": state, "at": "2026-12-12T00:00:00+00:00", "details": {}}))
    assert crawler.options[0] is None or crawler.options[0].known_url is None
