"""Q390: javlibrary / getchu / giga 检索结果与详情页都按番号核对, 对不上当没找到."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.base import Crawler
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.crawlers.parsing import is_listed_number, matching_number_indexes
from amane.crawlers.sites.getchu import GetchuCrawler
from amane.crawlers.sites.giga import GigaCrawler
from amane.crawlers.sites.javdb import JavDBCrawler
from amane.crawlers.sites.javlibrary import JavLibraryCrawler
from amane.crawlers.sites.kin8 import Kin8Crawler
from amane.crawlers.sites.prestige import PrestigeCrawler
from amane.crawlers.sites.sod_select import SodSelectCrawler
from amane.crawlers.sites.waap import WaapCrawler


@pytest.mark.parametrize(
    ("found", "query", "expected"),
    [
        ("abc-001", "ABC-001", True),
        ("ABC-0001", "ABC-001", True),  # 补零位数不同
        ("118ABC-001", "ABC-001", True),  # 站内多写开头的数字段
        ("ABC-0010", "ABC-001", False),
        ("ABD-001", "ABC-001", False),
        ("200ABC-001", "300ABC-001", False),
        ("", "ABC-001", False),
    ],
)
def test_is_listed_number(found: str, query: str, expected: bool) -> None:
    assert is_listed_number(found, query) is expected


def test_exact_entries_win_over_padded_ones() -> None:
    assert matching_number_indexes(["ABC-0001", "ABC-001", "ABC-001"], "ABC-001") == [1, 2]


def _javlibrary_item(href: str, number: str) -> str:
    return f'<div class="video"><a href="./?v={href}" title="{number} t"><div class="id">{number}</div></a></div>'


def _javlibrary_detail(number: str) -> str:
    return (
        f'<html><body><div id="video_id"><table><tr><td class="text">{number}</td></tr></table></div>'
        f'<h3 class="post-title text"><a>{number} title</a></h3></body></html>'
    )


def _javlibrary(*pages: str) -> JavLibraryCrawler:
    web = AsyncMock()
    web.get_text.side_effect = list(pages)
    return JavLibraryCrawler(client=HttpClient(web=web))


@pytest.mark.asyncio
async def test_javlibrary_list_without_the_number_is_a_miss() -> None:
    """没有一条对上时不退回第一条; 番号只是别的番号的开头也不算对上."""
    page = _javlibrary_item("a", "ABC-0010") + _javlibrary_item("b", "XYZ-001")
    assert await _javlibrary(page)._search_all(SearchQuery("ABC-001")) == []


@pytest.mark.asyncio
async def test_javlibrary_list_takes_only_matching_entries() -> None:
    page = _javlibrary_item("a", "ABC-0010") + _javlibrary_item("b", "ABC-001")
    urls = await _javlibrary(page)._search_all(SearchQuery("abc-001"))
    assert urls == ["https://www.javlibrary.com/cn/?v=b"]


@pytest.mark.asyncio
async def test_javlibrary_detail_of_another_number_is_dropped() -> None:
    crawler = _javlibrary(_javlibrary_item("a", "ABC-001"), _javlibrary_detail("ABC-002"))
    assert await crawler._fetch(SearchQuery("ABC-001")) is None


@pytest.mark.asyncio
async def test_javlibrary_detail_with_other_padding_is_kept() -> None:
    crawler = _javlibrary(_javlibrary_item("a", "ABC-0001"), _javlibrary_detail("ABC-0001"))
    result = await crawler._fetch(SearchQuery("ABC-001"))
    assert result is not None and result.number == "ABC-0001"


def _getchu_detail(title: str, number: str | None = None) -> str:
    row = f"<tr><td>品番：</td><td>{number}</td></tr>" if number else ""
    return f'<html><body><h1 id="soft-title">{title}</h1><table>{row}</table></body></html>'


def _getchu(*pages: str) -> GetchuCrawler:
    web = AsyncMock()
    web.get_text.side_effect = list(pages)
    return GetchuCrawler(client=HttpClient(web=web))


_GETCHU_LIST = '<a href="../soft.phtml?id=1">別の作品</a><a href="../soft.phtml?id=2">ABC-001 作品</a>'


@pytest.mark.asyncio
async def test_getchu_search_prefers_the_matching_entry() -> None:
    url = await _getchu(_GETCHU_LIST)._search(SearchQuery("abc-001"))
    assert url is not None and url.endswith("soft.phtml?id=2")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail", "query", "number"),
    [
        (_getchu_detail("作品の題名", "ABC-001"), "ABC-001", "ABC-001"),  # 品番栏对上
        (_getchu_detail("ABC-001 作品"), "abc-001", "ABC-001"),  # 标题首词对上
        (_getchu_detail("作品の題名 第1巻"), "作品の題名 第1巻", "作品の題名"),  # 拿标题当番号的目录
        (_getchu_detail("別の作品", "XYZ-002"), "ABC-001", None),
        (_getchu_detail("別の作品"), "ABC-001", None),
    ],
)
async def test_getchu_detail_must_match(detail: str, query: str, number: str | None) -> None:
    crawler = _getchu('<a href="../soft.phtml?id=1">x</a>', detail)
    result = await crawler._fetch(SearchQuery(query))
    assert (result.number if result else None) == number


def _giga_detail(number: str) -> str:
    return f'<div id="works_pic"><h5>t</h5></div><div id="works_txt"><dl><dt>作品番号</dt><dd>{number}</dd></dl></div>'


@pytest.mark.asyncio
@pytest.mark.parametrize(("page_number", "kept"), [("THPA-17", True), ("THPA-170", False), ("", False)])
async def test_giga_detail_must_match(page_number: str, kept: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    crawler = GigaCrawler(client=HttpClient(web=AsyncMock()))
    search: Any = '<div class="thumBox"><a href="/product/index.php?product_id=1"><img alt="THPA-17"></a></div>'
    monkeypatch.setattr(crawler, "_get_html", AsyncMock(side_effect=[search, _giga_detail(page_number)]))
    assert (await crawler._fetch(SearchQuery("THPA-17")) is not None) is kept


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [None, FileDuration(3600.0, 5.0, 5.0)])
@pytest.mark.parametrize(("page_number", "kept"), [("ABC-021", False), ("ABC-020", True)])
async def test_javdb_single_hit_is_checked(
    monkeypatch: pytest.MonkeyPatch, duration: FileDuration | None, page_number: str, kept: bool
) -> None:
    """检索只给一条也核详情页番号 (有没有文件时长两条路都核)."""
    crawler = JavDBCrawler(client=HttpClient(web=AsyncMock()))
    url = "https://javdb.com/v/x"
    monkeypatch.setattr(crawler, "_search", AsyncMock(return_value=url))
    monkeypatch.setattr(crawler, "_search_all", AsyncMock(return_value=[url]))
    page = MediaMetadata(number=page_number, title="t", source_url=url)
    monkeypatch.setattr(crawler, "_scrape_hit", AsyncMock(return_value=page))
    result = await crawler._fetch(SearchQuery("ABC-020", file_duration=duration))
    assert (result is page) is kept


@pytest.mark.parametrize(
    ("crawler_type", "found", "query"),
    [
        (Kin8Crawler, "3908", "KIN8-3908"),
        (PrestigeCrawler, "ABW-125", "TKTABW-125"),
        (SodSelectCrawler, "START-511", "START-511-V"),
        (WaapCrawler, "SWD-001", "1DT-SWD001"),
    ],
)
def test_sites_with_their_own_number_spelling(crawler_type: type[Crawler], found: str, query: str) -> None:
    crawler = crawler_type(client=HttpClient(web=AsyncMock()))
    assert crawler._matches_number(MediaMetadata(number=found, title="t"), SearchQuery(query))
