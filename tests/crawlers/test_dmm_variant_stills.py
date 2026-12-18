"""(fork) DMM 分卷剧照合并 (上游 PR #921): SGKI-013 正片页只放一部分剧照, 分卷 ``...13a`` / ``...13b`` 各带一组."""

from unittest.mock import AsyncMock

import pytest
import structlog

from amane.config.manager import SiteConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.dmm import Category, DmmCrawler, _parse_category
from amane.crawlers.sites.dmm_variant_stills import merge_variant_stills, variant_urls
from amane.net.errors import FailureReason, SourceError

_DIG = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid={}/"
_MONO = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid={}/"
MAIN = _DIG.format("1sgki00013")
VOL_A = _DIG.format("1sgki00013a")
VOL_B = _DIG.format("1sgki00013b")
VOL_C = _DIG.format("1sgki00013c")
NEW_SITE_A = "https://video.dmm.co.jp/av/content/?id=1sgki00013a"


def _digital(url: str) -> bool:
    return _parse_category(url) is Category.DIGITAL


@pytest.mark.parametrize(
    ("primary", "urls", "expected"),
    [
        # 只认正片 cid + 一个字母, 按 cid 排序; 正片自己、两个字母 (dod)、租赁商品 (尾 r)、通販页、别的片都不算
        (
            MAIN,
            [
                VOL_B,
                MAIN,
                VOL_A,
                _DIG.format("1sgki00013dod"),
                _DIG.format("1sgki00013r"),
                _MONO.format("1sgki00013c"),
                _DIG.format("1sgki00014a"),
            ],
            [VOL_A, VOL_B],
        ),
        # 新站 ``?id=`` 写法也认; 同一 cid 两种写法只取一个 (先出现的)
        (MAIN, [NEW_SITE_A, VOL_A], [NEW_SITE_A]),
        # 正片是通販页: 不合并 (分卷只在配信柜台)
        (_MONO.format("1sgki00013"), [VOL_A], []),
        # 按文件片长换成了某一卷: 以那一卷为准, 不合并兄弟卷
        (VOL_A, [MAIN, VOL_A, VOL_B], []),
        # 地址里取不到 cid
        ("https://www.dmm.co.jp/digital/videoa/-/list/", [VOL_A], []),
        (MAIN, [], []),
    ],
)
def test_variant_urls(primary: str, urls: list[str], expected: list[str]) -> None:
    assert variant_urls(primary, urls, DmmCrawler._url_content_id, _digital) == expected


def _page(thumb: list[str], stills: list[str]) -> MediaMetadata:
    return MediaMetadata(number="SGKI-013", title="t", runtime=120, thumb_urls=thumb, extrafanart=stills)


_PAGES: dict[str, MediaMetadata | None] = {
    MAIN: _page(["main-pl"], ["m1", "m2"]),
    VOL_A: _page(["a-pl"], ["a1", "m2"]),
    VOL_C: None,
}


def _crawler(urls: list[str], merge: bool | None) -> tuple[DmmCrawler, list[str]]:
    config = None if merge is None else SiteConfig(merge_variant_stills=merge)
    crawler = DmmCrawler(AsyncMock(spec=HttpClient), config)
    scraped: list[str] = []

    async def search(_query: SearchQuery) -> list[str]:
        return urls

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        scraped.append(url)
        if url == VOL_B:
            raise SourceError(FailureReason.TIMEOUT)
        return _PAGES[url]

    crawler._search_urls = search  # type: ignore[method-assign]
    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler, scraped


@pytest.mark.asyncio
async def test_fetch_appends_each_volume_cover_and_stills_after_the_main_stills() -> None:
    """正片剧照 → a (封面 + 剧照, 与正片重复的去掉); b 抓取失败只跳过它, c 没有数据也跳过."""
    crawler, scraped = _crawler([MAIN, VOL_A, VOL_B, VOL_C], merge=True)
    meta = await crawler.fetch(SearchQuery("SGKI-013"))
    assert meta is not None
    assert meta.extrafanart == ["m1", "m2", "a-pl", "a1"]
    assert meta.thumb_urls == ["main-pl"]
    assert scraped == [MAIN, VOL_A, VOL_B, VOL_C]


@pytest.mark.parametrize("merge", [False, None])
@pytest.mark.asyncio
async def test_fetch_without_the_setting_requests_no_volume(merge: bool | None) -> None:
    crawler, scraped = _crawler([MAIN, VOL_A, VOL_B, VOL_C], merge=merge)
    meta = await crawler.fetch(SearchQuery("SGKI-013"))
    assert meta is not None and meta.extrafanart == ["m1", "m2"]
    assert scraped == [MAIN]


@pytest.mark.asyncio
async def test_merge_returns_the_same_result_when_volumes_add_nothing() -> None:
    main = _page(["main-pl"], ["m1"])
    scrape = AsyncMock(return_value=_page(["m1"], ["m1"]))
    merged = await merge_variant_stills(main, [VOL_A], scrape, structlog.get_logger())
    assert merged is main
    scrape.assert_awaited_once_with(VOL_A)
