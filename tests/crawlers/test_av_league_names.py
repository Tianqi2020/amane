"""(fork) AV-LEAGUE 名单: 分头取回、断点续取、过期与认不出时的处理, 以及来源按名单找编号."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from amane.concurrency.priority import bind_task_priority
from amane.crawlers.actor.known_person import KnownPerson, known_person
from amane.crawlers.actor.sites import av_league
from amane.crawlers.actor.sites.av_league import AvLeagueActorCrawler, listed_page
from amane.crawlers.actor.sites.av_league_names import KEEP_DAYS, ListedPage, NameList
from amane.crawlers.host_gate import one_visit
from amane.crawlers.http import HttpClient
from amane.net.errors import SourceError
from tests.crawlers.test_av_league import BASE, PAGE_309, SEARCH_AOI, _error, _page, _web

pytestmark = pytest.mark.asyncio


class Site:
    """共 ``pages`` 页, 每页 2 位; 翻页链接只列到后面 ``window`` 页. ``failing`` 里的页码第一次取时失败."""

    def __init__(self, pages: int, *, window: int = 99, failing: set[int] | None = None) -> None:
        self.pages = pages
        self.window = window
        self.failing = failing or set()
        self.asked: list[tuple[int, int]] = []

    async def fetch(self, year: int, page: int) -> ListedPage:
        self.asked.append((year, page))
        await asyncio.sleep(0)
        if page in self.failing:
            self.failing.discard(page)
            raise RuntimeError(f"page {page}")
        cards = [(f"名前{page}", str(page)), ("同名", str(1000 + page))]
        return ListedPage(cards=cards, last=min(self.pages, page + self.window))


@pytest.mark.parametrize("window", [99, 2], ids=["列出全部页码", "只列出后面几页"])
async def test_waiting_actors_fetch_the_pages_together_once(tmp_path: Path, window: int) -> None:
    path = tmp_path / "av_league" / "names.json"
    site = Site(7, window=window)
    names = NameList(path)
    assert not await names.ready(site.fetch, build=False) and site.asked == []
    async with asyncio.timeout(5):
        assert all(await asyncio.gather(*(names.ready(site.fetch, build=True) for _ in range(4))))
    last_year = datetime.now(UTC).year - 1
    assert sorted(site.asked) == [(last_year, n) for n in range(1, 8)]
    assert names.ids("名前7") == {"7"} and names.ids("ﾅﾏｴ") == set()
    assert names.ids("同名") == {str(1000 + n) for n in range(1, 8)}

    reopened = NameList(path)
    assert await reopened.ready(site.fetch, build=True) and reopened.ids("名前3") == {"3"} and len(site.asked) == 7


async def test_a_failed_page_is_left_to_the_next_actor_and_the_rest_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "names.json"
    site = Site(4, failing={3})
    with pytest.raises(RuntimeError):
        await NameList(path).ready(site.fetch, build=True)
    reopened = NameList(path)  # 重启之后
    assert not await reopened.ready(site.fetch, build=False)
    assert await reopened.ready(site.fetch, build=True)
    assert [page for _, page in site.asked] == [1, 2, 3, 3, 4]


@pytest.mark.parametrize(
    ("name", "found"),
    [
        pytest.param("高橋しょう子", {"1"}, id="被截短的名字"),
        pytest.param("高橋しょう", {"1"}, id="正好五个字"),
        pytest.param("高橋しょこ子", set(), id="前五个字不同"),
        pytest.param("ひなたまりん", set(), id="前五个字对到两位"),
        pytest.param("葵つかさ子", set(), id="没有被截短"),
        pytest.param("葵", set(), id="只有名字的开头"),
        pytest.param("Tiffany Taylor", {"5"}, id="半角名字"),
        pytest.param("Tiffany", set(), id="半角名字没有被截短"),
        pytest.param("", set(), id="空白"),
    ],
)
async def test_long_names_are_cut_on_the_list(name: str, found: set[str]) -> None:
    async def fetch(_: int, page: int) -> ListedPage:
        cards = [("高橋しょう", "1"), ("ひなたまり", "2"), ("ひなたまり", "3"), ("葵つかさ", "4"), ("Tiffany Ta", "5")]
        return ListedPage(cards=cards, last=page)

    names = NameList(None)
    assert await names.ready(fetch, build=True) and names.ids(name) == found


async def test_an_expired_list_is_used_until_the_new_one_is_ready(tmp_path: Path) -> None:
    now = datetime(2026, 1, 5, tzinfo=UTC)
    names = NameList(tmp_path / "names.json", now=lambda: now)
    assert await names.ready(Site(2).fetch, build=True)
    now += timedelta(days=KEEP_DAYS + 1)
    site = Site(3, failing={2})
    assert await names.ready(site.fetch, build=False) and site.asked == []
    with pytest.raises(RuntimeError):
        await names.ready(site.fetch, build=True)
    assert names.ids("名前2") == {"2"} and names.ids("名前3") == set()
    assert await names.ready(site.fetch, build=True) and names.ids("名前3") == {"3"}


@pytest.mark.parametrize("page", [ListedPage(), ListedPage(last=9), ListedPage(cards=[("名前", "1")])])
async def test_an_unknown_page_is_not_asked_again(page: ListedPage) -> None:
    asked: list[int] = []

    async def fetch(_: int, number: int) -> ListedPage:
        asked.append(number)
        return page

    names = NameList(None)
    async with asyncio.timeout(5):
        assert not any(await asyncio.gather(*(names.ready(fetch, build=True) for _ in range(3))))
        assert not await names.ready(fetch, build=True)
    assert asked == [1]


@pytest.mark.parametrize("content", [b"", b"{", b'{"pages": {"a": 1}}'])
async def test_a_damaged_file_is_replaced(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "names.json"
    path.write_bytes(content)
    assert await NameList(path).ready(Site(1).fetch, build=True)
    assert await NameList(path).ready(Site(1).fetch, build=False)


async def test_a_file_that_cannot_be_written_does_not_stop_the_lookup(tmp_path: Path) -> None:
    (tmp_path / "av_league").write_text("不是文件夹", encoding="utf-8")
    names = NameList(tmp_path / "av_league" / "names.json")
    assert await names.ready(Site(2).fetch, build=True) and names.ids("名前2") == {"2"}


LINKS = '<a href="/actress-list/all-2025/all_all_default_2.html">2</a><a href="/actress-list/ctag/5_all_default_9.html">x</a>'
CARD = '<article class="l-box"><div class="l-name"><a href="/actress/{0}.html">{1}</a></div></article>'


@pytest.mark.parametrize(
    ("body", "cards", "last"),
    [
        pytest.param(CARD.format(309, "葵つかさ") + LINKS, [("葵つかさ", "309")], 2, id="和搜索结果一样的卡片"),
        pytest.param(
            '<a href="/actress/309.html"><img></a><a href="/actress/309.html">17796</a>'
            '<a href="/actress/309.html"> 葵つかさ </a>'
            f'<a href="/works-list/actress/309_2d_all_1.html">作品</a>{LINKS}',
            [("葵つかさ", "309")],
            2,
            id="只有链接",
        ),
        pytest.param(CARD.format(309, "葵つかさ（あおいつかさ）"), [("葵つかさ", "309")], 0, id="名字带读音"),
        pytest.param("", [], 0, id="空白页"),
    ],
)
async def test_listed_page(body: str, cards: list[tuple[str, str]], last: int) -> None:
    text = f'<a href="/actress/1.html">推荐</a><main id="contents">{body}</main>'
    assert listed_page(text) == ListedPage(cards=cards, last=last)


def _list_url(page: int) -> str:
    return f"{BASE}/actress-list/all-{datetime.now(UTC).year - 1}/all_all_default_{page}.html"


def _list_page(*cards: tuple[int, str]) -> str:
    return f'<main id="contents">{"".join(CARD.format(*card) for card in cards)}{LINKS}</main>'


LIST_PAGES = {
    _list_url(1): _list_page((309, "葵つかさ"), (7, "同名")),
    _list_url(2): _list_page((8, "同名")),
    PAGE_309: _page("actress_309"),
}


def _search_url(name: str) -> str:
    return f"{BASE}/search/search.php?k={av_league.quote(name)}"


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(av_league, "MIN_INTERVAL", 0.0)


async def _crawler_with_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profiles: dict[str, str] | None = None, **pages: str
) -> tuple[AvLeagueActorCrawler, list[str]]:
    web, requested = _web(LIST_PAGES | (profiles or {}) | {_search_url(name): text for name, text in pages.items()})
    crawler = AvLeagueActorCrawler(HttpClient(web=web), data_dir=tmp_path)
    monkeypatch.setattr(av_league, "LIST_WORTH_WAITING", 0)
    with bind_task_priority(-2):
        async with crawler.visit():
            meta = await crawler.fetch("葵つかさ")
    assert meta is not None and meta.name == "葵つかさ"
    assert requested == [_list_url(1), _list_url(2), PAGE_309]
    assert (tmp_path / "av_league" / "names.json").is_file()
    requested.clear()
    return crawler, requested


async def test_listed_names_are_not_searched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    crawler, requested = await _crawler_with_list(monkeypatch, tmp_path)
    async with crawler.visit():
        assert await crawler.fetch("同名") is None and requested == []  # 同名多人不猜
        assert await crawler.fetch("葵つかさ") is not None
    assert requested == [PAGE_309]


@pytest.mark.parametrize(
    ("priority", "searches"),
    [(-2, 0), (-3, 0), (-1, 1), (0, 1)],
    ids=["成批补抓", "新启用后的补抓", "影片带出的演员", "手动刮削"],
)
async def test_batch_retries_do_not_search_for_unlisted_actors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, priority: int, searches: int
) -> None:
    unlisted = ["名前一", "名前二"]
    crawler, requested = await _crawler_with_list(
        monkeypatch, tmp_path, **dict.fromkeys(unlisted, _page("search_no_result"))
    )
    async with crawler.visit():
        with bind_task_priority(priority):
            for name in unlisted:
                assert await crawler.fetch(name) is None
    assert requested == [_search_url(name) for name in unlisted[:searches]]


@pytest.mark.parametrize(
    ("known", "births", "found"),
    [
        pytest.param("1990-08-14", {7: "1990年8月14日", 8: "1985年1月2日"}, "7", id="一位的生日相同"),
        pytest.param("1990-08-14", {7: "不明", 8: "1990年8月14日"}, "8", id="另一位没有生日"),
        pytest.param("1990-08-15", {7: "1990年8月14日", 8: "1985年1月2日"}, None, id="都不相同"),
        pytest.param("1990-08-14", {7: "1990年8月14日", 8: "1990年8月14日"}, None, id="两位都相同"),
        pytest.param(None, {}, None, id="库里没有生日"),
    ],
)
async def test_same_name_is_settled_by_the_known_birthday(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, known: str | None, births: dict[int, str], found: str | None
) -> None:
    page = _page("actress_309").replace("葵つかさ", "同名")
    assert "1990年8月14日" in page
    pages = {f"{BASE}/actress/{i}.html": page.replace("1990年8月14日", born) for i, born in births.items()}
    crawler, requested = await _crawler_with_list(monkeypatch, tmp_path, pages)
    token = known_person.set(KnownPerson(display_name="同名", birthday=known))
    try:
        meta = await crawler.fetch("同名")
    finally:
        known_person.reset(token)
    assert (meta.provider_ids["av_league"] if meta is not None else None) == found and requested == list(pages)


async def test_unlisted_actor_is_searched_with_her_first_names_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unlisted = ["名前一", "名前二", "名前三", "名前四", "名前五"]
    crawler, requested = await _crawler_with_list(
        monkeypatch, tmp_path, **dict.fromkeys(unlisted, _page("search_no_result"))
    )
    for _ in range(2):  # 每位演员分别计算
        async with crawler.visit():
            for name in unlisted:
                assert await crawler.fetch(name) is None
        assert requested == [_search_url(name) for name in unlisted[: av_league.SEARCHES_WITH_LIST]]
        requested.clear()
    async with crawler.visit():
        for name in unlisted:
            await crawler.fetch(name)
        assert await crawler.fetch("葵つかさ") is not None  # 搜索次数用完之后仍在名单里找


@pytest.mark.parametrize(
    ("priority", "waiting", "listed"),
    [(-2, 3, True), (-2, 2, False), (0, 3, False)],
    ids=["排队的够多", "排队的不多", "手动刮削"],
)
async def test_the_list_is_fetched_only_for_a_long_queue(
    monkeypatch: pytest.MonkeyPatch, priority: int, waiting: int, listed: bool
) -> None:
    web, requested = _web(LIST_PAGES | {SEARCH_AOI: _page("search_aoi_tsukasa")})
    client = HttpClient(web=web)
    crawler = AvLeagueActorCrawler(client)
    monkeypatch.setattr(av_league, "LIST_WORTH_WAITING", 3)

    async def queued() -> None:
        async with one_visit(client, av_league.HOST):
            pass

    async with crawler.visit():
        others = [asyncio.create_task(queued()) for _ in range(waiting)]
        await asyncio.sleep(0)
        with bind_task_priority(priority):
            assert await crawler.fetch("葵つかさ") is not None
    await asyncio.gather(*others)
    assert requested == ([_list_url(1), _list_url(2)] if listed else [SEARCH_AOI]) + [PAGE_309]


async def test_search_continues_when_the_list_is_not_recognized(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {_list_url(1): _page("search_no_result"), SEARCH_AOI: _page("search_aoi_tsukasa")}
    web, requested = _web(LIST_PAGES | pages)
    crawler = AvLeagueActorCrawler(HttpClient(web=web))
    monkeypatch.setattr(av_league, "LIST_WORTH_WAITING", 0)
    with bind_task_priority(-2):
        for _ in range(2):
            assert await crawler.fetch("葵つかさ") is not None
    assert requested == [_list_url(1), SEARCH_AOI, PAGE_309, SEARCH_AOI, PAGE_309]


async def test_a_limited_list_page_fails_this_actor_only(monkeypatch: pytest.MonkeyPatch) -> None:
    web, _ = _web(LIST_PAGES | {_list_url(2): _error(_list_url(2), 429)})
    crawler = AvLeagueActorCrawler(HttpClient(web=web))
    monkeypatch.setattr(av_league, "LIST_WORTH_WAITING", 0)
    with bind_task_priority(-2), pytest.raises(SourceError) as failed:
        await crawler.fetch("葵つかさ")
    assert failed.value.http_status == 429
