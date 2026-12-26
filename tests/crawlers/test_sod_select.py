"""SOD select 官网: 检索候选核对品番、特典版取舍、详情页解析 (含打码字原样保留)、未命中、番号路由.

``fixtures/sod_select/`` 是 2026-12-18 经日本出口用 curl 现取的真实页面 (gzip 保存, 未改动): ``search_*`` 是 ``/show/<品番>`` 的检索结果,
``video_*`` 是详情页 ``/video/<站内 id>/``. 21471 = SDNM-534; 26227 = START-511 普通版, 26229 = 其特典版 (品番 ``START-511-V``);
27154 = START-558 特典版 (品番 ``START-558-V``); 31730 = GUN-791, 简介里有站点自己写的伏字「女の〇」; 16635 = SDNM-231 (检索 SDNM-534 的首条, 不是同一部).
网络一律假通道, 不联网.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from amane.aggregate import AggregatedMetadata
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery, film_actors
from amane.crawlers.sites.sod_select import SOD_SELECT_PREFIXES, SodSelectCrawler, candidate_ids, page_number
from amane.net.errors import RequestError
from amane.plugins.models import SourceTrait

if TYPE_CHECKING:
    from collections.abc import Mapping

FIXTURES = Path(__file__).parent / "fixtures" / "sod_select"
BASE = "https://sod-select.com"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _listing(*ids: int) -> str:
    return "<html><body>" + "".join(f'<a href="{BASE}/video/{i}/">x</a>' for i in ids) + "</body></html>"


def _crawler(pages: Mapping[str, str | Exception]) -> tuple[SodSelectCrawler, list[str]]:
    """按 URL 应答的假通道; 返回请求过的 URL 列表 (没登记的地址当测试错误)."""
    web = AsyncMock()
    requested: list[str] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append(url)
        assert url in pages, f"多出的请求: {url}"
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return page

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


REFERENCE = "テスト作品 ●春の散歩 (公園編)"
TITLE_URL = f"{BASE}/show/{quote('テスト作品 春の散歩 公園編')}"
NUMBER_URL = f"{BASE}/show/SDMU-100"


def _cards(*cards: tuple[int, str]) -> str:
    return (
        "<html><body><ul>"
        + "".join(
            f'<li><a href="{BASE}/video/{i}/"><h2 class="videotitle rl_wd" title="{title}">{title}</h2></a></li>'
            for i, title in cards
        )
        + "</ul></body></html>"
    )


def _video(number: str, title: str = "テスト作品") -> str:
    return (
        f'<html><body><h1><span class="ttl_inner_videotitle">{title}</span></h1>'
        f'<div class="video_detail_info"><table><tr><th>品番</th><td>{number}</td></tr></table></div></body></html>'
    )


def _query(title: str | None, number: str = "SDMU-100") -> SearchQuery:
    return SearchQuery(number=number, partial_result=AggregatedMetadata(number=number, title=title))


def test_runs_after_other_sources_and_knows_sod_create_prefixes() -> None:
    assert SourceTrait.NEEDS_PARTIAL in SodSelectCrawler.profile().traits
    assert {"STAR", "MOGI", "MMGH", "SDMUA", "MSFH", "SUWK"} <= SOD_SELECT_PREFIXES


@pytest.mark.asyncio
async def test_title_search_picks_the_right_number_in_a_series() -> None:
    crawler, requested = _crawler(
        {
            TITLE_URL: _cards(
                (1, "まったく別の映像集"), (2, "テスト作品 春の散歩 公園編 2"), (3, "テスト作品 ○春の散歩（公園編）")
            ),
            f"{BASE}/video/3/": _video("SDMU-101"),
            f"{BASE}/video/2/": _video("SDMU-100"),
        }
    )
    result = await crawler.fetch(_query(REFERENCE))
    assert result is not None and result.number == "SDMU-100"
    assert requested == [TITLE_URL, f"{BASE}/video/3/", f"{BASE}/video/2/"]  # 按相似度从高到低, 不按番号搜


@pytest.mark.asyncio
async def test_title_search_reads_at_most_three_pages_then_falls_back() -> None:
    title = "テスト作品 春の散歩 公園編"
    crawler, requested = _crawler(
        {
            TITLE_URL: _cards(*((i, title) for i in range(1, 6))),
            NUMBER_URL: _cards((1, title), (9, title), (8, "まったく別の映像集")),
            **{f"{BASE}/video/{i}/": _video(f"SDMU-20{i}") for i in (1, 2, 3)},
            f"{BASE}/video/9/": _video("SDMU-100"),
        }
    )
    result = await crawler.fetch(_query(REFERENCE))
    assert result is not None and result.source_url == f"{BASE}/video/9/"
    # 核对过的不重复取, 相似度低的不取
    assert requested == [TITLE_URL, *(f"{BASE}/video/{i}/" for i in (1, 2, 3)), NUMBER_URL, f"{BASE}/video/9/"]


@pytest.mark.asyncio
async def test_when_no_card_is_alike_the_two_closest_are_still_checked() -> None:
    """参照片名与站上写法对不上: 按番号搜时仍核对最像的两条."""
    cards = _cards((1, "まったく別の映像集"), (2, "テスト作品 夜の読書"), (3, "テスト作品 春の料理教室"))
    crawler, requested = _crawler(
        {
            TITLE_URL: _cards((4, "無関係")),
            NUMBER_URL: cards,
            f"{BASE}/video/3/": _video("SDMU-201"),
            f"{BASE}/video/2/": _video("SDMU-100"),
        }
    )
    result = await crawler.fetch(_query(REFERENCE))
    assert result is not None and result.source_url == f"{BASE}/video/2/"
    assert requested == [TITLE_URL, NUMBER_URL, f"{BASE}/video/3/", f"{BASE}/video/2/"]


@pytest.mark.asyncio
async def test_reference_unlike_every_card_counts_as_no_reference() -> None:
    """参照片名与全部卡片毫无相同之处 (别的语言): 按番号搜时核对前 5 条."""
    cards = _cards(*((i, f"まったく別の映像集{i}") for i in range(1, 7)))
    pages = {f"{BASE}/video/{i}/": _video(f"SDMU-20{i}") for i in range(1, 5)}
    pages[f"{BASE}/video/5/"] = _video("SDMU-100")
    title = "Spring Walk in the Park"
    url = f"{BASE}/show/{quote(title)}"
    crawler, requested = _crawler({url: _cards(), NUMBER_URL: cards, **pages})
    result = await crawler.fetch(_query(title))
    assert result is not None and result.source_url == f"{BASE}/video/5/"
    assert requested == [url, NUMBER_URL, *(f"{BASE}/video/{i}/" for i in range(1, 6))]


@pytest.mark.asyncio
async def test_two_closest_are_checked_when_every_alike_card_was_already_checked() -> None:
    title = "テスト作品 春の散歩 公園編"
    alike = (1, title)
    crawler, requested = _crawler(
        {
            TITLE_URL: _cards(alike),
            NUMBER_URL: _cards(
                alike, (4, "まったく別の映像集"), (2, "テスト作品 夜の読書"), (3, "テスト作品 春の料理教室")
            ),
            f"{BASE}/video/1/": _video("SDMU-201"),
            f"{BASE}/video/3/": _video("SDMU-202"),
            f"{BASE}/video/2/": _video("SDMU-100"),
        }
    )
    result = await crawler.fetch(_query(REFERENCE))
    assert result is not None and result.source_url == f"{BASE}/video/2/"
    assert requested == [TITLE_URL, f"{BASE}/video/1/", NUMBER_URL, f"{BASE}/video/3/", f"{BASE}/video/2/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [NUMBER_URL, f"{BASE}/video/2/"], ids=["检索页", "详情页"])
async def test_bonus_found_by_title_survives_a_failing_number_search(failing: str) -> None:
    title = "テスト作品 春の散歩 公園編"
    bonus = (1, f"【特典版】{title}")
    pages: dict[str, str | Exception] = {
        TITLE_URL: _cards(bonus),
        NUMBER_URL: _cards(bonus, (2, title)),
        f"{BASE}/video/1/": _video("SDMU-100-V", f"【特典版】{title}"),
    }
    pages[failing] = RequestError(failing, "boom")
    crawler, _ = _crawler(pages)
    result = await crawler.fetch(_query(title))
    assert result is not None and result.source_url == f"{BASE}/video/1/"


@pytest.mark.asyncio
async def test_failing_number_search_without_a_fallback_is_an_error() -> None:
    crawler, _ = _crawler({TITLE_URL: _cards(), NUMBER_URL: RequestError(NUMBER_URL, "boom")})
    with pytest.raises(RequestError):
        await crawler.fetch(_query(REFERENCE))


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [None, "散歩●"])
async def test_without_a_usable_title_only_the_number_is_searched(title: str | None) -> None:
    crawler, requested = _crawler(
        {NUMBER_URL: _cards((1, "まったく別の映像集")), f"{BASE}/video/1/": _video("SDMU-100")}
    )
    assert await crawler.fetch(_query(title)) is not None
    assert requested == [NUMBER_URL, f"{BASE}/video/1/"]


@pytest.mark.asyncio
async def test_title_search_keywords_are_capped() -> None:
    long_title = "あ" * 40
    url = f"{BASE}/show/{quote('あ' * 30)}"
    crawler, requested = _crawler({url: _cards(), NUMBER_URL: _cards()})
    assert await crawler.fetch(_query(long_title)) is None
    assert requested == [url, NUMBER_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("found_by", ["title", "number"])
async def test_truncated_reference_title_matches_the_full_title(found_by: str) -> None:
    """参照片名是截短版 (带「…」): 与全名的二字组相似度不到 0.6, 按包含关系认."""
    full = "テスト作品の春の散歩" + "公園と川辺と商店街をゆっくり歩いて回る長い記録映像の完全版"
    url = f"{BASE}/show/{quote('テスト作品の春の散歩')}"
    card = _cards((1, full))
    crawler, requested = _crawler(
        {
            url: card if found_by == "title" else _cards(),
            NUMBER_URL: card,
            f"{BASE}/video/1/": _video("SDMU-100"),
        }
    )
    assert await crawler.fetch(_query("テスト作品の春の散歩…")) is not None
    expected = [url] if found_by == "title" else [url, NUMBER_URL]
    assert requested == [*expected, f"{BASE}/video/1/"]


@pytest.mark.asyncio
async def test_short_contained_title_is_not_enough() -> None:
    """不足 8 个字的片段不按包含关系认: 按片名那一步不取它."""
    card = _cards((1, "春の散歩道" + "公園と川辺と商店街をゆっくり歩いて回る長い記録映像"))
    url = f"{BASE}/show/{quote('春の散歩道')}"
    crawler, requested = _crawler({url: card, NUMBER_URL: card, f"{BASE}/video/1/": _video("SDMU-100")})
    assert await crawler.fetch(_query("春の散歩道")) is not None
    assert requested == [url, NUMBER_URL, f"{BASE}/video/1/"]


@pytest.mark.asyncio
async def test_identical_title_ranks_before_one_that_only_contains_it() -> None:
    title = "テスト作品 春の散歩 公園編"
    crawler, requested = _crawler(
        {
            TITLE_URL: _cards((1, f"{title} おまけの長い続きの記録"), (2, title)),
            f"{BASE}/video/2/": _video("SDMU-100"),
        }
    )
    assert await crawler.fetch(_query(title)) is not None
    assert requested == [TITLE_URL, f"{BASE}/video/2/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("plain_exists", [True, False])
async def test_bonus_found_by_title_waits_for_the_number_search(plain_exists: bool) -> None:
    """按片名只找到特典版: 按番号再找普通版, 没有才用特典版 (取过的页面不再请求)."""
    title = "テスト作品 春の散歩 公園編"
    cards = [(1, f"【特典版】{title}")] + ([(2, title)] if plain_exists else [])
    pages = {
        TITLE_URL: _cards(cards[0]),
        NUMBER_URL: _cards(*cards),
        f"{BASE}/video/1/": _video("SDMU-100-V", f"【特典版】{title}"),
    }
    if plain_exists:
        pages[f"{BASE}/video/2/"] = _video("SDMU-100", title)
    crawler, requested = _crawler(pages)
    result = await crawler.fetch(_query(title))
    assert result is not None
    assert result.source_url == f"{BASE}/video/{2 if plain_exists else 1}/"
    expected = [TITLE_URL, f"{BASE}/video/1/", NUMBER_URL] + ([f"{BASE}/video/2/"] if plain_exists else [])
    assert requested == expected
