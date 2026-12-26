"""(fork) minnano 认不出的页面不当「站内没有」; 整站暂停时主机门与浏览器都不发请求."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import host_gate
from amane.crawlers.actor.sites import minnano
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.minnano_film import ListedWork, MinnanoFilmCrawler, _Budget  # pyright: ignore[reportPrivateUsage]
from amane.net.errors import FailureReason, SourceError
from amane.net.exit_errors import ExitsUnavailable
from amane.net.http import RateLimiters
from amane.net.proxy_pool import ExitHealth, ExitRouter
from tests.helpers import LOAD_TOLERANT_TIMEOUT

HOST = "www.minnano-av.com"
URL = f"https://{HOST}/actress1.html"
JUNK = "<html><body>please verify you are human</body></html>"
NO_RESULT = "<html><head><title>検索結果 - みんなのAV.com</title></head><body></body></html>"
FIXTURE = Path(__file__).parent / "fixtures" / "actor" / "minnano_actress.html"


class _Pages(HttpClient):
    def __init__(self, *pages: str) -> None:
        super().__init__(web=AsyncMock())
        self.pages = list(pages)
        self.requested = 0

    async def get_html(self, url: str, **_: object) -> str:
        self.requested += 1
        return self.pages.pop(0)


@pytest.fixture
def on_node(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """让第一次请求像是经节点发出的."""
    barred: list[str] = []

    def challenged(host: str) -> bool:
        barred.append(host)
        return len(barred) == 1

    monkeypatch.setattr(minnano, "challenged_on_node", challenged)
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    return barred


def test_real_pages_are_recognized() -> None:
    assert minnano.is_minnano_page(FIXTURE.read_text(encoding="utf-8"))
    assert minnano.is_minnano_page(NO_RESULT)
    assert not minnano.is_minnano_page(JUNK)


@pytest.mark.asyncio
async def test_junk_from_a_node_is_fetched_again_on_the_original_route(on_node: list[str]) -> None:
    client = _Pages(JUNK, NO_RESULT)
    assert await minnano.get_minnano_page(client, URL, {}) == NO_RESULT
    assert client.requested == 2 and on_node == [HOST]


@pytest.mark.asyncio
async def test_page_still_unrecognized_is_an_error_not_a_miss(on_node: list[str]) -> None:
    crawler = minnano.MinnanoActorCrawler(_Pages(JUNK, JUNK))
    with pytest.raises(SourceError) as info:
        await crawler.fetch("名前")
    assert info.value.reason is FailureReason.EMPTY_RESPONSE


@pytest.mark.asyncio
async def test_no_search_result_is_still_a_miss(on_node: list[str]) -> None:
    client = _Pages(NO_RESULT)
    assert await minnano.MinnanoActorCrawler(client).fetch("名前") is None
    assert client.requested == 1 and on_node == []


def _halted_router() -> tuple[ExitHealth, ExitRouter]:
    health = ExitHealth()
    return health, ExitRouter({}, health, RateLimiters(default_rate=100))


@pytest.mark.asyncio
async def test_queued_requests_fail_at_once_when_the_site_pauses() -> None:
    health, router = _halted_router()
    web: Any = AsyncMock()
    web.exit_router = router
    client = HttpClient(web=web)
    sent: list[int] = []

    async def call() -> None:
        sent.append(1)
        await asyncio.sleep(0.01)  # 另一个请求这时已经在排队
        health.pause_host(HOST, 600, ("minnano",))

    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        results = await asyncio.gather(
            *[host_gate.paced(client, HOST, 10_000.0, call) for _ in range(3)], return_exceptions=True
        )
    assert len(sent) == 1
    assert [type(r) for r in results[1:]] == [ExitsUnavailable, ExitsUnavailable]
    with pytest.raises(ExitsUnavailable):
        await host_gate.paced(client, HOST, 10_000.0, call)


@pytest.mark.asyncio
async def test_browser_is_not_used_while_the_site_is_paused() -> None:
    health, router = _halted_router()
    health.pause_host(HOST, 600, ("minnano",))
    web: Any = SimpleNamespace(exit_router=router)
    browser: Any = SimpleNamespace(solver_configured=False)
    client = HttpClient(web=web, browser=browser)
    with pytest.raises(ExitsUnavailable):
        await client._render(URL)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_only_two_different_unrecognized_urls_in_a_row_cool_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    client = _Pages(JUNK, JUNK, NO_RESULT, JUNK, JUNK)
    gate = host_gate.gate_for(client, HOST)

    async def fetch(url: str) -> None:
        with pytest.raises(SourceError):
            await minnano.get_minnano_page(client, url, None)

    await fetch(URL)
    await fetch(URL)  # 同一网址不算第二个
    assert gate.cooldown_remaining() == 0
    await minnano.get_minnano_page(client, URL, None)  # 正常页面: 从头数
    await fetch(f"{URL}?a")
    assert gate.cooldown_remaining() == 0
    await fetch(f"{URL}?b")
    assert gate.cooldown_remaining() > 0


@pytest.mark.asyncio
async def test_unrecognized_work_page_falls_back_to_the_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    crawler = MinnanoFilmCrawler(_Pages(JUNK))
    listed = ListedWork(href="av1.html", title="作品名")
    found = await crawler._from_listed("TSTA-123", URL, listed, _Budget(3))  # pyright: ignore[reportPrivateUsage]
    assert found is not None and found.title == "作品名"
