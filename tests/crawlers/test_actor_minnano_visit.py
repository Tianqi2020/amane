"""minnano 一位演员的几页取完, 才轮到下一位."""

from __future__ import annotations

import asyncio
from collections import Counter
from urllib.parse import parse_qs, urlsplit

import pytest

from amane.crawlers import host_gate
from amane.crawlers.actor.base import MAX_EXTRA_FILM_PAGES, film_window_start
from amane.crawlers.actor.sites.minnano import MinnanoActorCrawler
from amane.crawlers.http import HttpClient
from tests.crawlers.test_av_league import _web
from tests.helpers import LOAD_TOLERANT_TIMEOUT

pytestmark = pytest.mark.asyncio

PAGES = 1 + MAX_EXTRA_FILM_PAGES


class _Pages(HttpClient):
    """每页都有「下一页」, 作品日期都晚于库里最早的影片: 每位演员都会翻到上限."""

    def __init__(self) -> None:
        super().__init__(web=_web({})[0])
        self.requested: list[str] = []

    async def get_html(self, url: str, **_: object) -> str:
        await asyncio.sleep(0)
        parts = urlsplit(url)
        self.requested.append(parts.path)
        page = int(parse_qs(parts.query).get("page", ["1"])[0])
        return (
            '<div class="act-profile"><h2>名前</h2></div>'
            f'<div class="pagination"><a href="{parts.path}?page={page + 1}">次へ</a></div>'
        )


@pytest.mark.parametrize("by_visit", [True, False], ids=["逐位", "不逐位时轮着取"])
async def test_one_actor_is_finished_before_the_next(monkeypatch: pytest.MonkeyPatch, by_visit: bool) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    client = _Pages()
    crawler = MinnanoActorCrawler(client)

    async def one(actor: int) -> None:
        film_window_start.set("2000-01-01")
        url = f"{crawler.base_url}/actress{actor}.html"
        if by_visit:
            async with crawler.visit():
                await crawler.fetch_known(url)
        else:
            await crawler.fetch_known(url)

    await asyncio.gather(*(one(i) for i in range(1, 4)))
    assert Counter(client.requested) == {f"/actress{i}.html": PAGES for i in range(1, 4)}
    in_turn = [f"/actress{i}.html" for i in range(1, 4) for _ in range(PAGES)]
    assert (client.requested == in_turn) is by_visit


async def test_a_failed_visit_lets_the_next_one_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    crawler = MinnanoActorCrawler(_Pages())
    with pytest.raises(RuntimeError):
        async with crawler.visit():
            raise RuntimeError
    entered = False
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT), crawler.visit():
        entered = True
    assert entered
