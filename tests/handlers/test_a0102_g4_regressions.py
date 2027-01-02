"""(fork) 台账复核为「已修」的几条的回归用例."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor.sites.javdb import JavDBActorCrawler
from amane.crawlers.actor.sites.wikipedia import WikipediaActorCrawler
from amane.crawlers.actor.sites.xslist import XsListActorCrawler
from amane.crawlers.http import HttpClient
from amane.crawlers.queue_clock import QueueClock, queue_wait
from amane.handlers.actor_defer import QUEUE_CAP_DETAIL, fetch_with_queue_cap
from amane.net.errors import FailureReason, SourceError

from ..crawlers.test_javdb_login_wall import _no_hit_page
from .test_actor_defer import _javdb, _QueuedJavdbClient


async def test_q24_javdb_no_hit_page_with_login_popup_is_a_miss() -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _no_hit_page()
    assert await JavDBActorCrawler(client=client)._search("沙月恵奈") is None


async def test_q218_a_long_queued_javdb_fetch_is_put_aside() -> None:
    async def queued() -> None:
        with queue_wait():
            await asyncio.sleep(30)

    with pytest.raises(SourceError) as info:
        await fetch_with_queue_cap(queued, QueueClock(), 0.2, poll=0.05)
    assert info.value.detail == QUEUE_CAP_DETAIL


async def test_q230_search_hit_fetches_the_detail_page_in_the_same_task() -> None:
    client = _QueuedJavdbClient(0.0, 0.8)
    meta = await fetch_with_queue_cap(lambda: _javdb(client).fetch("Alice"), QueueClock(), 0.2, poll=0.05)
    assert meta is not None
    assert len(client.urls) == 2  # 一次搜索、一次详情页


def test_q282_xslist_images_are_downloaded_with_the_page_clearance() -> None:
    profile = XsListActorCrawler.profile()
    assert profile.clearance_downloads
    assert profile.solver_only


async def test_q287_wikipedia_page_goes_through_get_html(tmp_path: Path) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = SourceError(FailureReason.CLOUDFLARE_CHALLENGE)
    crawler = WikipediaActorCrawler(client=client)
    with pytest.raises(SourceError):
        await crawler._fetch_wiki_page({"jawiki": {"title": "三上悠亜"}})
    assert client.get_html.await_count >= 1
