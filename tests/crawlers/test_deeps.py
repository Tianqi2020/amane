"""DEEP'S 官网: 作品页解析, 不存在判定, 番号写法, 番号路由.

``dveh-999.html`` 是手作的最小页面: 只复刻真实页面的 DOM 结构 (``main`` 内 ``table.t1/t2/t3``、``figure.jacket``、
``ul.sample_img``、``div.item_content``), 值全是虚构的 (真实作品的题材与简介不适合入库); ``missing.html`` 是真实不存在页
(``curl -x http://127.0.0.1:1082 "https://deeps.net/item/detail.php?dvdms-99999"``, 2026-12-09). 网络一律假通道.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.deeps import DeepsCrawler, page_slug
from amane.net.errors import FailureReason, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "deeps"
URL = "https://deeps.net/item/detail.php?dveh-999"


def _crawler(page: str) -> tuple[DeepsCrawler, AsyncMock]:
    web = AsyncMock()
    web.get_text.return_value = (FIXTURES / page).read_text(encoding="utf-8")
    return DeepsCrawler(HttpClient(web=web)), web


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, web = _crawler("dveh-999.html")

    result = await crawler.fetch(SearchQuery(number="DVEH-999"))

    assert result == MediaMetadata(
        number="DVEH-999",
        title="テスト作品 ベスト集",
        studio="ディープス",
        release="2026-05-08",
        release_physical="2026-05-08",
        runtime=240,
        tags=["ドラマ", "ベスト・総集編"],
        series="テストシリーズ",
        plot="架空のテスト作品の紹介文です。\n二段落目の紹介文です。",
        thumb_urls=["https://deeps.net/item/img/dveh/dveh-999.jpg"],
        extrafanart=[f"https://deeps.net/item/sample/dveh/dveh-999-{i:04d}.jpg" for i in range(1, 4)],
        source_url=URL,
    )
    web.get_text.assert_awaited_once()
    assert web.get_text.await_args.args == (URL,)


@pytest.mark.asyncio
async def test_page_with_other_number_is_rejected() -> None:
    """站点把入参转到相近番号的另一部时, 页面自报的品番与请求不一致就是未命中."""
    crawler, _ = _crawler("dveh-999.html")

    assert await crawler.fetch(SearchQuery(number="DVEH-998")) is None


@pytest.mark.asyncio
async def test_page_without_parsable_number_is_rejected() -> None:
    crawler, web = _crawler("dveh-999.html")
    web.get_text.return_value = web.get_text.return_value.replace("DVEH-999 / 3,180", "品番未定 /")

    assert await crawler.fetch(SearchQuery(number="DVEH-999")) is None


@pytest.mark.asyncio
async def test_missing_page_is_not_found() -> None:
    """不存在的番号回 200 与「廃盤もしくは存在しません」, 没有作品信息表."""
    crawler, _ = _crawler("missing.html")

    with pytest.raises(SourceError) as caught:
        await crawler.fetch(SearchQuery(number="DVDMS-99999"))
    assert caught.value.reason is FailureReason.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["DVEH-999", "dveh999", "DVEH 999", "dveh_999"])
async def test_number_spellings_hit_same_page(number: str) -> None:
    crawler, web = _crawler("dveh-999.html")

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
    crawler, web = _crawler("dveh-999.html")

    assert await crawler.fetch(SearchQuery(number="DVMM")) is None
    web.get_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "accepted"),
    [
        ("DVDMS-026", True),
        ("dvmm453", True),
        ("TKDVEH-005", True),
        ("DVEH-999", True),
        ("SSIS-001", False),
        ("MIDV-001", False),
        ("DVD-001", False),  # 前缀必须整段相等, 不按开头匹配
        ("", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web = _crawler("dveh-999.html")

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.get_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_page_without_table_and_without_notice_is_a_failure_not_a_miss() -> None:
    """没有作品信息表, 但页面里也没有「廃盤もしくは存在しません」: 不当查无此片 (可能是改版或被拦), 返回 None."""
    web = AsyncMock()
    web.get_text.return_value = "<html><body><main><h1>Maintenance</h1></main></body></html>"
    crawler = DeepsCrawler(HttpClient(web=web))
    assert await crawler.fetch(SearchQuery(number="DVEH-999")) is None


@pytest.mark.asyncio
async def test_cast_and_director_names_are_taken() -> None:
    """出演栏写真名时收人名, 写企划描述 / 素人称呼时不收; 监督栏的名字进 directors."""
    text = (FIXTURES / "dveh-999.html").read_text(encoding="utf-8")
    cast = "".join(
        f'<a href="index.php?w_{name}">{name}</a>\u3000'
        for name in ("架空花子", "フライト帰りの４名", "花子さん", "MIYABI")
    )
    text = text.replace('<a href="index.php?w_テスト企画">テスト企画</a>', cast)
    text = text.replace(
        "<th>監督</th>\n                <td>", '<th>監督</th>\n                <td><a href="x">架空太郎</a>'
    )
    web = AsyncMock()
    web.get_text.return_value = text

    result = await DeepsCrawler(HttpClient(web=web)).fetch(SearchQuery(number="DVEH-999"))

    assert result is not None
    assert [actor.name for actor in result.actors] == ["架空花子", "MIYABI"]
    assert result.directors == ["架空太郎"]
