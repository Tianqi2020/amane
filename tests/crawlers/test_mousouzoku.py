"""妄想族系官网: 详情页解析, 302 → /404.html 判未命中, 番号写法, 番号路由.

夹具是真实页面, 只裁掉页头页脚与推荐区 (保留作品区, 不改任何字段); 网络一律假通道.
采集: ``curl -x http://127.0.0.1:25970 "https://www.mousouzoku-av.com/works/detail/dpmx001/"`` (2026-12-09);
不存在的品番回 ``302 Location: /404.html`` (空正文).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.mousouzoku import MousouzokuCrawler, page_slug

FIXTURES = Path(__file__).parent / "fixtures" / "mousouzoku"
URL = "https://www.mousouzoku-av.com/works/detail/dpmx001/"


def _crawler(status: int, text: str = "") -> tuple[MousouzokuCrawler, AsyncMock]:
    web = AsyncMock()
    web.request.return_value = SimpleNamespace(status_code=status, text=text)
    return MousouzokuCrawler(HttpClient(web=web)), web


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, web = _crawler(200, (FIXTURES / "dpmx001.html").read_text(encoding="utf-8"))

    result = await crawler.fetch(SearchQuery(number="DPMX-001"))

    assert result is not None
    assert result.plot is not None
    assert result.plot.startswith("AVS collector’s × 風間ゆみ × Dopamix 夢コラボ！")
    assert result == MediaMetadata(
        number="DPMX-001",
        title="セレビッチ！〜誘惑の完全着衣〜",
        actors=[{"name": "風間ゆみ", "gender": "female"}],
        studio="AVS collector’s",
        release="2014-09-25",
        release_physical="2014-09-25",
        runtime=140,
        tags=["フェチ", "熟女", "女優物", "CFNM"],
        plot=result.plot,
        # 封面 pl.jpg 是横版全封, 写 thumb; 剧照取大图 jp-NN, 不取缩略图 js-NN.
        thumb_urls=["https://www.mousouzoku-av.com/contents/works/dpmx/dpmx001/dpmx001pl.jpg?1773209299"],
        extrafanart=[
            f"https://www.mousouzoku-av.com/contents/works/dpmx/dpmx001/dpmx001jp-{i:02d}.jpg?1773209299"
            for i in range(1, 11)
        ],
        source_url=URL,
    )
    # 不跟随重定向.
    assert web.request.await_args.args == ("GET", URL)
    assert web.request.await_args.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 404])
async def test_redirect_or_error_is_a_miss(status: int) -> None:
    """不存在的品番 302 到 ``/404.html``: 当作未命中, 不取重定向目标."""
    crawler, web = _crawler(status)

    assert await crawler.fetch(SearchQuery(number="USBA-9999")) is None
    web.request.assert_awaited_once()


@pytest.mark.asyncio
async def test_page_without_work_block_returns_none() -> None:
    crawler, _ = _crawler(200, "<html><body><p>404</p></body></html>")

    assert await crawler.fetch(SearchQuery(number="DPMX-001")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["DPMX-001", "dpmx001", "DPMX-1", "DPMX 001"])
async def test_number_spellings_hit_same_page(number: str) -> None:
    crawler, web = _crawler(200)

    assert await crawler._search(SearchQuery(number=number)) == URL
    web.request.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "slug"),
    [("USBA-094", "usba094"), ("herk1", "herk001"), ("HNM-1234", "hnm1234"), ("", None), ("HERK", None)],
)
def test_page_slug(number: str, slug: str | None) -> None:
    assert page_slug(number) == slug


@pytest.mark.parametrize(
    ("number", "accepted"),
    [
        ("DPMX-001", True),
        ("usba094", True),
        ("AVSA-001", True),
        ("HERK-001", True),
        ("SSIS-001", False),
        ("DPM-001", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web = _crawler(200)

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.request.assert_not_awaited()
