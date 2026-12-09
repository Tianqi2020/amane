"""DEEP'S 官网: 作品页解析, 不存在判定, 番号写法, 番号路由.

夹具是真实页面, 只裁掉与解析无关的页头页脚与被注释掉的推荐区 (保留 ``<main>`` 内的作品区, 不改任何字段); 网络一律假通道.
采集: ``curl -x http://127.0.0.1:25970 "https://deeps.net/item/detail.php?mmgo-020"`` (2026-12-09).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.deeps import DeepsCrawler, page_slug

FIXTURES = Path(__file__).parent / "fixtures" / "deeps"
URL = "https://deeps.net/item/detail.php?mmgo-020"


def _crawler(page: str) -> tuple[DeepsCrawler, AsyncMock]:
    web = AsyncMock()
    web.get_text.return_value = (FIXTURES / page).read_text(encoding="utf-8")
    return DeepsCrawler(HttpClient(web=web)), web


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, web = _crawler("mmgo-020.html")

    result = await crawler.fetch(SearchQuery(number="MMGO-020"))

    # 简介是站点原文整段, 只核对首尾与长度, 其余字段全等.
    assert result is not None
    assert result.plot is not None
    assert result.plot.startswith("お待たせしました！素人ナンパの殿堂マジックミラーシリーズBESTの登場です！")
    assert result.plot.endswith("２枚組10時間の永久保存版です！")
    assert len(result.plot) == 219
    assert result == MediaMetadata(
        number="MMGO-020",
        title=(
            "素人ナンパAV No.１宣言！ＭＭ号＆マジックミラー便 2024年下半期に乗車した本物素人娘 総勢120人の中から極上素人娘50人を厳選収録!! "
            "プレミアム作品集 ２枚組10時間永久保存版スペシャル!!"
        ),
        studio="ディープス",
        release="2026-11-03",
        release_physical="2026-11-03",
        runtime=600,
        tags=["素人", "素人顔出し", "【ベスト・総集編】"],
        series="ザ・マジックミラー／MM号（旧称：マジックミラー号）",
        plot=result.plot if result else None,
        thumb_urls=["https://deeps.net/item/img/mmgo/mmgo-020.jpg"],
        trailer_urls=["https://www.dmm.co.jp/litevideo/-/part/=/cid=mmgo020/size=1280_720/"],
        extrafanart=[f"https://deeps.net/item/sample/mmgo/mmgo-020-{i:04d}.jpg" for i in range(1, 11)],
        source_url=URL,
    )
    # 出演栏是企划描述、监督栏是制作公司: 都不进 actors / directors.
    assert result is not None
    assert result.actors == []
    assert result.directors == []
    web.get_text.assert_awaited_once()
    assert web.get_text.await_args.args == (URL,)


@pytest.mark.asyncio
async def test_missing_page_returns_none() -> None:
    """不存在的番号回 200 与「廃盤もしくは存在しません」, 没有作品信息表."""
    crawler, _ = _crawler("missing.html")

    assert await crawler.fetch(SearchQuery(number="DVDMS-99999")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["MMGO-020", "mmgo020", "MMGO-20", "MMGO 020", "mmgo_020"])
async def test_number_spellings_hit_same_page(number: str) -> None:
    crawler, web = _crawler("mmgo-020.html")

    assert await crawler._search(SearchQuery(number=number)) == URL
    web.get_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "slug"),
    [("DVDMS-026", "dvdms-026"), ("dvmm453", "dvmm-453"), ("TKDVEH-5", "tkdveh-005"), ("DVMM-1234", "dvmm-1234")],
)
def test_page_slug(number: str, slug: str) -> None:
    assert page_slug(number) == slug


@pytest.mark.parametrize("number", ["", "DVMM", "453", "DVMM-45X"])
def test_page_slug_rejects_unshaped_numbers(number: str) -> None:
    assert page_slug(number) is None


@pytest.mark.asyncio
async def test_unshaped_number_sends_no_request() -> None:
    crawler, web = _crawler("mmgo-020.html")

    assert await crawler.fetch(SearchQuery(number="DVMM")) is None
    web.get_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "accepted"),
    [
        ("DVDMS-026", True),
        ("dvmm453", True),
        ("TKDVEH-005", True),
        ("MMGO-020", True),
        ("SSIS-001", False),
        ("MIDV-001", False),
        ("DVD-001", False),  # 前缀必须整段相等, 不按开头匹配
        ("", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web = _crawler("mmgo-020.html")

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.get_text.assert_not_awaited()
