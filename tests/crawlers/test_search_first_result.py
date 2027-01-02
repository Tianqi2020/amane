"""(fork) Q390: 检索结果都对不上查询番号时, 任何来源都不盲取首条."""

from __future__ import annotations

import ast
import pkgutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import amane.crawlers.sites
from amane.crawlers.base import Crawler
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.getchu import GetchuCrawler

SITES = Path(amane.crawlers.sites.__path__[0])

#: ``_search`` 里取列表首条的写法只许出现在这些来源, 理由是那张列表已按番号筛过或由番号直接推出.
_FILTERED_BEFORE_FIRST = {
    "dmm": "_search_urls 只收番号对得上的商品",
    "javbus": "_search_all 按番号筛",
    "javdb": "_search_all 按番号筛",
    "javlibrary": "_search_all 按番号筛",
    "hmv": "刮削走自己的 _fetch, 逐个核对カタログNo",
}


def _takes_first(source: str) -> bool:
    for fn in ast.walk(ast.parse(source)):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "_search":
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Return) and isinstance(node.value, ast.IfExp)):
                    continue
                body = node.value.body
                if isinstance(body, ast.Subscript) and isinstance(body.slice, ast.Constant) and body.slice.value == 0:
                    return True
    return False


def test_no_source_falls_back_to_the_first_search_result() -> None:
    offenders = {
        m.name for m in pkgutil.iter_modules([str(SITES)]) if _takes_first((SITES / f"{m.name}.py").read_text("utf-8"))
    }
    assert offenders == set(_FILTERED_BEFORE_FIRST)


def _detail(number: str) -> str:
    return f'<html><body><h1 id="soft-title">作品</h1><table><tr><td>品番：</td><td>{number}</td></tr></table></body></html>'


def _getchu(*pages: str) -> tuple[Crawler, AsyncMock]:
    web = AsyncMock()
    web.get_text.side_effect = list(pages)
    return GetchuCrawler(client=HttpClient(web=web)), web


_TWO = '<a href="../soft.phtml?id=1">別の作品</a><a href="../soft.phtml?id=2">もう一つ</a>'


@pytest.mark.asyncio
async def test_getchu_picks_the_entry_whose_page_has_the_number() -> None:
    crawler, _ = _getchu(_TWO, _detail("XYZ-002"), _detail("ABC-001"), _detail("ABC-001"))
    url = await crawler._search(SearchQuery("ABC-001"))
    assert url is not None and url.endswith("soft.phtml?id=2")


@pytest.mark.asyncio
async def test_getchu_takes_nothing_when_no_page_has_the_number() -> None:
    crawler, web = _getchu(_TWO, _detail("XYZ-002"), _detail("XYZ-003"))
    assert await crawler._search(SearchQuery("ABC-001")) is None
    assert web.get_text.await_count == 3
