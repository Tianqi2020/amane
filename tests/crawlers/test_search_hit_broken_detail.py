"""(fork) 搜索命中但详情页取不到番号是暂时失败 (会再试), 不按查无此片结案. 页面与番号都是编的."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.base import Crawler
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FetchOptions, FileDuration, SearchQuery
from amane.crawlers.sites.javdb import JavDBCrawler
from amane.crawlers.sites.javlibrary import JavLibraryCrawler
from amane.net.errors import FailureReason, SourceError

NUMBER = "ZZZ-001"
_HALF_PAGE = "<html><head></head><body><div id='video_id'>"
_ERROR_PAGE = "<html><body><p>Something went wrong</p></body></html>"

_JAVDB_SEARCH = f"<a class='box' href='/v/abc'><div class='video-title'><strong>{NUMBER}</strong> t</div></a>"
_JAVDB_TWO = _JAVDB_SEARCH + _JAVDB_SEARCH.replace("/v/abc", "/v/def")
_JAVDB_DETAIL = f'<a class="button is-white copy-to-clipboard" data-clipboard-text="{NUMBER}">copy</a>'
_JAVLIBRARY_SEARCH = f'<div class="video"><a href="./?v=javx" title="{NUMBER} t">x</a></div>'


def _crawler(cls: type[Crawler], *pages: str) -> tuple[Crawler, AsyncMock]:
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = list(pages)
    return cls(client=client), client


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [_HALF_PAGE, _ERROR_PAGE], ids=["half_page", "error_page"])
@pytest.mark.parametrize(
    ("cls", "search"),
    [(JavDBCrawler, _JAVDB_SEARCH), (JavLibraryCrawler, _JAVLIBRARY_SEARCH)],
    ids=["javdb", "javlibrary"],
)
async def test_hit_without_number_is_a_temporary_failure(cls: type[Crawler], search: str, broken: str) -> None:
    crawler, _ = _crawler(cls, search, broken)

    with pytest.raises(SourceError) as exc:
        await crawler._fetch(SearchQuery(NUMBER))

    assert exc.value.reason is FailureReason.EMPTY_RESPONSE


@pytest.mark.asyncio
async def test_known_url_without_number_still_falls_back_to_search() -> None:
    crawler, client = _crawler(JavDBCrawler, _ERROR_PAGE, _JAVDB_SEARCH, _JAVDB_DETAIL)
    known = f"{crawler.base_url}/v/old"

    meta = await crawler._fetch(SearchQuery(NUMBER), FetchOptions(known_url=known))

    assert meta is not None and meta.number == NUMBER
    assert client.get_html.await_count == 3


def _with_file() -> SearchQuery:
    return SearchQuery(NUMBER, file_duration=FileDuration(7200, tolerance_percent=10.0, tolerance_minutes=5.0))


@pytest.mark.asyncio
async def test_one_broken_entry_among_same_numbers_is_skipped() -> None:
    crawler, _ = _crawler(JavDBCrawler, _JAVDB_TWO, _ERROR_PAGE, _JAVDB_DETAIL)

    meta = await crawler._fetch(_with_file())

    assert meta is not None and meta.number == NUMBER


@pytest.mark.asyncio
async def test_all_same_number_entries_broken_is_a_temporary_failure() -> None:
    crawler, _ = _crawler(JavDBCrawler, _JAVDB_TWO, _ERROR_PAGE, _HALF_PAGE)

    with pytest.raises(SourceError) as exc:
        await crawler._fetch(_with_file())

    assert exc.value.reason is FailureReason.EMPTY_RESPONSE
