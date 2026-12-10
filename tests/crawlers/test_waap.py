"""WAAP 官网: 检索 → 详情, itemcode 比对, 不存在判定, 番号路由.

夹具是真实页面 (Shift-JIS 原页转存为 UTF-8), 只保留检索结果里命中的那一项与详情页的作品区, 不改任何字段;
采集: ``curl -x http://127.0.0.1:25970 "https://www.waap.co.jp/work/search.php/ECB173?key01=ECB173&key02=&onrls=new&limit=15&pg=1"``
与 ``…/work/item.php/ECB173?itemcode=ECB173`` (2026-12-09). 网络一律假通道.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.waap import WaapCrawler, _display_number
from amane.enums import ActorGender

FIXTURES = Path(__file__).parent / "fixtures" / "waap"
BASE = "https://www.waap.co.jp"
ECB_SEARCH = f"{BASE}/work/search.php/ECB173?key01=ECB173&key02=&onrls=new&limit=15&pg=1"
ECB_ITEM = f"{BASE}/work/item.php/ECB173?itemcode=ECB173"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _crawler(pages: dict[str, str]) -> tuple[WaapCrawler, list[tuple[str, str]]]:
    """按 URL 应答的假通道; 返回 (URL, 编码) 请求记录, 没声明的地址直接失败."""
    web = AsyncMock()
    requested: list[tuple[str, str]] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append((url, str(kwargs.get("encoding"))))
        if url in pages:
            return pages[url]
        msg = f"未声明的请求: {url}"
        raise AssertionError(msg)

    web.get_text.side_effect = get_text
    return WaapCrawler(HttpClient(web=web)), requested


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, requested = _crawler({ECB_SEARCH: _page("search_ecb173.html"), ECB_ITEM: _page("item_ecb173.html")})

    result = await crawler.fetch(SearchQuery(number="ECB-173"))

    assert result == MediaMetadata(
        number="ECB-173",
        title="唾液だだ漏れ接吻と精子を飲むフェラチオ",
        actors=[
            FilmActor(name=name, gender=ActorGender.FEMALE)
            for name in ("南日菜乃", "逢見リカ", "小日向める", "中城葵", "星野ねね", "谷村凪咲", "久和原せいら")
        ],
        studio="ワープエンタテインメント",
        publisher="cobra",
        runtime=143,
        tags=["人妻", "ごっくん", "フェラ", "企画", "単体作品"],
        series="唾液だだ漏れ接吻と精子を飲むフェラチオ",
        # 站点只有「発売月」, 没有日期: release 不写.
        poster_urls=[f"{BASE}/hskhsk/itbig/ECB173.jpg"],
        thumb_urls=[f"{BASE}/hskhsk/itsub/ECB173.jpg"],
        extrafanart=[f"{BASE}/hskhsk/SampleBImg/ECB173_{i:02d}.jpg" for i in range(1, 7)],
        source_url=ECB_ITEM,
    )
    # 检索 + 详情共两次请求, 页面是 Shift-JIS.
    assert requested == [(ECB_SEARCH, "cp932"), (ECB_ITEM, "cp932")]


@pytest.mark.asyncio
async def test_prefixed_itemcode_is_found_by_unprefixed_number() -> None:
    """itemcode 带 ``1DT-`` 前缀 (``1DT-SWD001``), 按 ``SWD-001`` 查也要对上."""
    search = f"{BASE}/work/search.php/SWD001?key01=SWD001&key02=&onrls=new&limit=15&pg=1"
    crawler, _ = _crawler({search: _page("search_swd001.html")})

    url = await crawler._search(SearchQuery(number="SWD-001"))

    assert url == f"{BASE}/work/item.php/1DT-SWD001?itemcode=1DT-SWD001"


@pytest.mark.asyncio
async def test_search_result_with_other_number_is_rejected() -> None:
    """检索命中的 itemcode 与查询番号的前缀或数值不一致时不取详情."""
    search = f"{BASE}/work/search.php/ECB174?key01=ECB174&key02=&onrls=new&limit=15&pg=1"
    crawler, requested = _crawler({search: _page("search_ecb173.html")})

    assert await crawler.fetch(SearchQuery(number="ECB-174")) is None
    assert [url for url, _ in requested] == [search]


@pytest.mark.asyncio
async def test_no_results_returns_none() -> None:
    search = f"{BASE}/work/search.php/ZZZZ999?key01=ZZZZ999&key02=&onrls=new&limit=15&pg=1"
    crawler, requested = _crawler({search: _page("search_none.html")})

    assert await crawler.fetch(SearchQuery(number="ZZZZ-999")) is None
    assert len(requested) == 1


@pytest.mark.asyncio
async def test_missing_item_page_returns_none() -> None:
    """详情页没有「品番」栏即不存在 (站点回 200)."""
    crawler, _ = _crawler({ECB_ITEM: _page("item_missing.html")})

    assert await crawler._scrape(ECB_ITEM) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["ECB-173", "ecb173", "ECB 173"])
async def test_number_spellings_search_the_same_key(number: str) -> None:
    crawler, requested = _crawler({ECB_SEARCH: _page("search_ecb173.html")})

    assert await crawler._search(SearchQuery(number=number)) == ECB_ITEM
    assert requested[0][0] == ECB_SEARCH


@pytest.mark.asyncio
async def test_unshaped_number_sends_no_request() -> None:
    crawler, requested = _crawler({})

    assert await crawler.fetch(SearchQuery(number="ECB")) is None
    assert requested == []


@pytest.mark.parametrize(
    ("number", "accepted"),
    [("ECB-173", True), ("dtsl001", True), ("SWD-001", True), ("SSIS-001", False), ("EC-173", False), ("", False)],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, requested = _crawler({})

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    assert requested == []


@pytest.mark.asyncio
async def test_item_page_with_other_number_is_rejected() -> None:
    """检索已核对过 itemcode; 详情页自报的品番与地址里的 itemcode 不一致时再丢弃一次."""
    other = f"{BASE}/work/item.php/ECB174?itemcode=ECB174"
    crawler, _ = _crawler({other: _page("item_ecb173.html")})

    assert await crawler._scrape(other) is None


@pytest.mark.parametrize(
    ("code", "expected"),
    [("ECB173", "ECB-173"), ("1DT-SWD001", "SWD-001"), ("DTSL001", "DTSL-001"), ("ecb173", "ECB-173")],
)
def test_display_number_matches_other_sites(code: str, expected: str) -> None:
    assert _display_number(code) == expected
