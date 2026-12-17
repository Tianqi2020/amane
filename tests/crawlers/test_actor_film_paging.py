"""作品表没列全时为覆盖库里影片日期多翻页: 有上限, 够早就停, 没设窗口不翻."""

from __future__ import annotations

import pytest

from amane.crawlers.actor.base import MAX_EXTRA_FILM_PAGES, ActorCrawler, film_window_start, merge_film_pages
from amane.crawlers.actor.models import ActorMetadata

pytestmark = pytest.mark.asyncio


class _Fake(ActorCrawler):
    @classmethod
    def profile(cls):  # type: ignore[override]
        raise NotImplementedError

    async def _search(self, name: str) -> str | None:
        return None

    async def _scrape(self, url: str) -> ActorMetadata | None:
        return None


def _page(n: int) -> ActorMetadata:
    return ActorMetadata(name="甲", film_numbers=[f"P-{n}"], films_oldest=f"20{20 - n}-01-01", films_complete=False)


async def _walk(start: str | None) -> tuple[ActorMetadata | None, list[str]]:
    loaded: list[str] = []

    async def load(url: str) -> str:
        loaded.append(url)
        return f'<a class="next" href="/p{len(loaded) + 1}">next</a>'

    def parse(text: str, url: str) -> ActorMetadata | None:
        return _page(int(url.rsplit("/p", 1)[1]))

    crawler = object.__new__(_Fake)
    token = film_window_start.set(start)
    try:
        merged = await crawler._more_film_pages(
            _page(1),
            '<a class="next" href="/p2">n</a>',
            "https://x.test/a",
            next_xpath="//a[@class='next']/@href",
            load=load,
            parse=parse,
        )
    finally:
        film_window_start.reset(token)
    return merged, loaded


async def test_no_window_means_no_extra_request() -> None:
    merged, loaded = await _walk(None)
    assert loaded == [] and merged is not None and merged.film_numbers == ["P-1"]


async def test_stops_once_the_page_reaches_the_library_dates() -> None:
    merged, loaded = await _walk("2018-06-01")  # 第 2 页最早 2018-01-01 已够早
    assert len(loaded) == 1 and merged is not None and merged.film_numbers == ["P-1", "P-2"]
    assert merged.films_oldest == "2018-01-01"


async def test_extra_pages_are_capped() -> None:
    merged, loaded = await _walk("1990-01-01")
    assert len(loaded) == MAX_EXTRA_FILM_PAGES and merged is not None


def test_merge_keeps_order_and_earliest_date() -> None:
    a = ActorMetadata(name="甲", film_numbers=["A-1", "B-2"], films_oldest="2020-01-01")
    b = ActorMetadata(name="甲", film_numbers=["B-2", "C-3"], films_oldest="2019-05-05", films_complete=True)
    m = merge_film_pages(a, b)
    assert m.film_numbers == ["A-1", "B-2", "C-3"] and m.films_oldest == "2019-05-05" and m.films_complete
