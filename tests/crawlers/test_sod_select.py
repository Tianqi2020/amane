"""SOD select 官网: 检索候选核对品番、特典版取舍、详情页解析 (含打码字原样保留)、未命中、番号路由.

``fixtures/sod_select/`` 是 2026-12-18 经日本出口用 curl 现取的真实页面 (gzip 保存, 未改动): ``search_*`` 是 ``/show/<品番>`` 的检索结果,
``video_*`` 是详情页 ``/video/<站内 id>/``. 21471 = SDNM-534; 26227 = START-511 普通版, 26229 = 其特典版 (品番 ``START-511-V``);
27154 = START-558 特典版 (品番 ``START-558-V``); 31730 = GUN-791, 简介里有站点自己写的伏字「女の〇」; 16635 = SDNM-231 (检索 SDNM-534 的首条, 不是同一部).
网络一律假通道, 不联网.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery, film_actors
from amane.crawlers.sites.sod_select import SOD_SELECT_PREFIXES, SodSelectCrawler, candidate_ids, page_number

FIXTURES = Path(__file__).parent / "fixtures" / "sod_select"
BASE = "https://sod-select.com"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _listing(*ids: int) -> str:
    return "<html><body>" + "".join(f'<a href="{BASE}/video/{i}/">x</a>' for i in ids) + "</body></html>"


def _crawler(pages: dict[str, str]) -> tuple[SodSelectCrawler, list[str]]:
    """按 URL 应答的假通道; 返回请求过的 URL 列表 (没登记的地址当测试错误)."""
    web = AsyncMock()
    requested: list[str] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append(url)
        assert url in pages, f"多出的请求: {url}"
        return pages[url]

    web.get_text.side_effect = get_text
    return SodSelectCrawler(HttpClient(web=web)), requested


def test_page_number_pads_to_three_digits() -> None:
    assert page_number("sdnm534") == "SDNM-534"
    assert page_number("START_58") == "START-058"
    assert page_number("???") is None


def test_candidate_ids_dedupe_keep_order_and_cap() -> None:
    assert candidate_ids(_listing(5, 5, 4, 3, 2, 1, 0)) == ["5", "4", "3", "2", "1"]


@pytest.mark.asyncio
async def test_hit_skips_wrong_first_candidate_and_parses_fields() -> None:
    crawler, requested = _crawler(
        {
            f"{BASE}/show/SDNM-534": _page("search_sdnm534"),
            f"{BASE}/video/16635/": _page("video_16635"),
            f"{BASE}/video/21471/": _page("video_21471"),
        }
    )

    result = await crawler.fetch(SearchQuery(number="SDNM-534"))

    assert requested == [f"{BASE}/show/SDNM-534", f"{BASE}/video/16635/", f"{BASE}/video/21471/"]  # 命中后不再多取
    assert result is not None
    assert result.number == "SDNM-534"
    assert result.title == "身長177cm 官能的で艶やかな美脚　高村澪　33歳 AV DEBUT"
    assert result.actors == film_actors(["高村澪"])
    assert result.studio == "SODクリエイト"
    assert result.runtime == 168  # 2:47:41
    assert result.series == "AV-DEBUT本物人妻"
    assert result.directors == ["黒田悠斗"]
    assert result.tags[:3] == ["単体作品", "デビュー作品", "スレンダー"]
    assert len(result.tags) == len(set(result.tags))
    assert (result.plot or "").startswith("身長177cm モデルと見間違うほどの完璧なスタイルをもつ人妻高村澪。")
    assert result.release is None  # 页面的「出品日」是上架日, 不是发售日
    assert result.thumb_urls == [
        "https://proxyimgs.sod-select.com/vip-videoprem2200/up/thumb2/202511/21/5/202511215aL0RNh7.jpg"
    ]
    assert result.source_url == f"{BASE}/video/21471/"


@pytest.mark.asyncio
async def test_mask_characters_kept_verbatim() -> None:
    crawler, _ = _crawler({f"{BASE}/show/GUN-791": _listing(31730), f"{BASE}/video/31730/": _page("video_31730")})

    result = await crawler.fetch(SearchQuery(number="GUN-791"))

    assert result is not None
    assert result.number == "GUN-791"
    assert result.studio == "RADIX"
    assert "女の〇が履いて蒸れた靴" in (result.plot or "")


@pytest.mark.asyncio
async def test_plain_edition_preferred_over_bonus_edition() -> None:
    crawler, requested = _crawler(
        {
            f"{BASE}/show/START-511": _listing(26229, 26227),
            f"{BASE}/video/26229/": _page("video_26229"),
            f"{BASE}/video/26227/": _page("video_26227"),
        }
    )

    result = await crawler.fetch(SearchQuery(number="START-511"))

    assert result is not None
    assert result.source_url == f"{BASE}/video/26227/"
    assert "特典版" not in (result.title or "")
    assert result.number == "START-511"
    assert len(requested) == 3


@pytest.mark.asyncio
async def test_bonus_edition_used_when_only_one_and_suffix_dropped_from_number() -> None:
    crawler, _ = _crawler({f"{BASE}/show/START-558": _listing(27154), f"{BASE}/video/27154/": _page("video_27154")})

    result = await crawler.fetch(SearchQuery(number="START-558"))

    assert result is not None
    assert result.number == "START-558"
    assert (result.title or "").startswith("【特典版】")


@pytest.mark.asyncio
async def test_no_matching_candidate_is_a_miss_not_a_failure() -> None:
    crawler, _ = _crawler({f"{BASE}/show/SDMU-999": _listing(16635), f"{BASE}/video/16635/": _page("video_16635")})

    assert await crawler.fetch(SearchQuery(number="SDMU-999")) is None


@pytest.mark.asyncio
async def test_empty_listing_is_a_miss() -> None:
    crawler, requested = _crawler({f"{BASE}/show/SDMU-998": "<html><body>0件</body></html>"})

    assert await crawler.fetch(SearchQuery(number="SDMU-998")) is None
    assert requested == [f"{BASE}/show/SDMU-998"]


def test_routes_by_number_prefix() -> None:
    crawler, _ = _crawler({})
    assert "SDNM" in SOD_SELECT_PREFIXES
    assert crawler.accepts(SearchQuery(number="SDNM-534"))
    assert crawler.accepts(SearchQuery(number="start511"))
    assert not crawler.accepts(SearchQuery(number="SSIS-001"))


@pytest.mark.asyncio
async def test_unclaimed_detail_pages_are_capped() -> None:
    """搜索取回却没有被 ``_scrape`` 取走的详情页最多留 ``_PAGE_CACHE_SIZE`` 份 (LRU), 不无限累积."""
    from amane.crawlers.sites import sod_select

    crawler, _ = _crawler({})
    for i in range(sod_select._PAGE_CACHE_SIZE + 5):
        crawler._keep(f"{BASE}/video/{i}/", "x")
    assert len(crawler._pages) == sod_select._PAGE_CACHE_SIZE
    assert (
        f"{BASE}/video/0/" not in crawler._pages
        and f"{BASE}/video/{sod_select._PAGE_CACHE_SIZE + 4}/" in crawler._pages
    )


def test_default_site_config_declares_rate_limit_and_japan_exit() -> None:
    from amane.config.manager import _SITE_CONFIG_DEFAULTS
    from amane.enums import SiteName

    assert _SITE_CONFIG_DEFAULTS[SiteName.SOD_SELECT] == {"rate_limit": 0.2, "exit_region": "jp"}
