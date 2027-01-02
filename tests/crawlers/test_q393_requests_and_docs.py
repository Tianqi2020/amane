"""(fork) Q393 (G-03b): 同一页不请求两次; 文档写的兜底字段与默认兜底顺序和代码一致."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.config import manager
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.avsox import AvsoxCrawler
from amane.crawlers.sites.fc2 import FC2Crawler
from amane.crawlers.sites.kin8 import Kin8Crawler
from amane.crawlers.sites.xcity import XCityCrawler
from amane.parsing.file_info import ContentType

DOCS = Path(__file__).parents[2] / "docs" / "dev"

_FC2 = '<div class="items_article_headerTitleInArea"></div><div class="items_article_MainitemThumb"><img alt="t" src="/a.jpg"/></div>'
_KIN8 = "<html><head><title>t</title></head><body></body></html>"
_XCITY_LIST = '<table class="resultList"><a href="/avod/detail/?id=1">x</a></table>'
_XCITY = '<span id="program_detail_title">t</span><span id="hinban">ABC-123</span>'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("crawler", "number", "page"),
    [(FC2Crawler, "FC2-1234567", None), (Kin8Crawler, "KIN8-1234", _KIN8), (XCityCrawler, "ABC-123", _XCITY)],
    ids=["fc2", "kin8", "xcity"],
)
async def test_q393_the_detail_page_is_requested_once(crawler: type, number: str, page: str | None) -> None:
    asked: list[str] = []

    async def get_text(url: str, **_: object) -> str:
        asked.append(url)
        if "result_published" in url:
            return _XCITY_LIST
        return page if page is not None else _fc2_page()

    web = AsyncMock()
    web.get_text.side_effect = get_text
    await crawler(HttpClient(web=web)).fetch(SearchQuery(number=number))
    assert asked and len(asked) == len(set(asked)), asked


def _fc2_page() -> str:
    return f'<div data-section="userInfo">{_FC2}</div>'


@pytest.mark.asyncio
async def test_q393_avsox_asks_for_the_csrf_page_once() -> None:
    web = AsyncMock()
    web.get_text.return_value = '<meta name="csrf-token" content="FAKE-CSRF">'
    web.post_json.return_value = {"code": 200, "data": []}
    crawler = AvsoxCrawler(HttpClient(web=web))
    await crawler.fetch(SearchQuery(number="ABC-123"))
    await crawler.fetch(SearchQuery(number="ABC-124"))
    assert web.get_text.await_count == 1


def test_q393_docs_list_every_default_rescue_source_in_order() -> None:
    code = [str(s) for s in manager._DEFAULT_RESCUE_ROUTES[ContentType.CENSORED]]
    for name in ("content-routes.md", "crawlers.md"):
        text = (DOCS / name).read_text(encoding="utf-8")
        chain = re.search(r"wayback_dmm → [a-z0-9_ →]+", text)
        assert chain is not None and [s.strip() for s in chain[0].split("→")] == code, name


def test_q393_docs_do_not_understate_rescue_fields() -> None:
    text = "".join((DOCS / n).read_text(encoding="utf-8") for n in ("content-routes.md", "crawlers.md"))
    wrong = [
        r"avbase[^.。;\n]{0,40}只补(演员| `actors`)(?![与和、])",
        r"只补(演员| `actors`)[^.。;\n]{0,10}同 avbase",
        r"wayback_mgstage\*\*? 只补片长",
        r"只允许补片长",
        r"只补\*\*简介\*\*|\*\*jav321\*\*[^;\n]{0,30}只补简介",
        r"每部最多 2 次可用性查询",
    ]
    assert [pattern for pattern in wrong if re.search(pattern, text)] == []
