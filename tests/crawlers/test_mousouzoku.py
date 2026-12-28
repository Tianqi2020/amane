"""妄想族系官网: 详情页解析, 302 → /404.html 判未命中, 番号写法, 番号路由.

夹具是真实页面, 只裁掉页头页脚与推荐区 (保留作品区, 不改任何字段); 网络一律假通道.
采集: ``curl -x http://127.0.0.1:1082 "https://www.mousouzoku-av.com/works/detail/dpmx001/"`` (2026-12-09);
不存在的品番回 ``302 Location: /404.html`` (空正文).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.mousouzoku import MousouzokuCrawler, page_slug
from amane.enums import ActorGender
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "mousouzoku"
URL = "https://www.mousouzoku-av.com/works/detail/dpmx001/"


def _crawler(status: int, text: str = "") -> tuple[MousouzokuCrawler, AsyncMock]:
    web = AsyncMock()
    web.request.return_value = SimpleNamespace(
        status_code=status,
        text=text,
        content=text.encode("utf-8"),
        url=URL,
        headers={"Location": "/404.html", "Content-Type": "text/html; charset=utf-8"},
    )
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
        actors=[FilmActor(name="風間ゆみ", gender=ActorGender.FEMALE)],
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
@pytest.mark.parametrize("status", [301, 302])
async def test_redirect_is_a_miss_and_logs_location(status: int) -> None:
    """不存在的品番 302 到 ``/404.html`` (真实通道对带 Location 的 3xx 直接返回响应): 当作未命中, 目标记进日志."""
    crawler, web = _crawler(status)

    with capture_logs() as logs, pytest.raises(SourceError) as info:
        await crawler.fetch(SearchQuery(number="USBA-9999"))
    assert info.value.reason is FailureReason.NOT_FOUND
    web.request.assert_awaited_once()
    assert any(e.get("location") == "/404.html" and e.get("status") == status for e in logs)


@pytest.mark.asyncio
async def test_http_404_error_is_a_miss_but_other_errors_propagate() -> None:
    """真实通道对 4xx / 5xx 抛 ``RequestError`` 而不是返回响应: 404 上报 NOT_FOUND (未命中), 5xx 照旧上报."""
    crawler, web = _crawler(200)
    web.request.side_effect = RequestError(
        URL, RequestFailure(kind=FailureKind.HTTP_STATUS, status=404, message="HTTP 404")
    )
    with pytest.raises(RequestError) as miss:
        await crawler.fetch(SearchQuery(number="DPMX-001"))
    assert miss.value.reason is FailureReason.NOT_FOUND

    web.request.side_effect = RequestError(
        URL, RequestFailure(kind=FailureKind.HTTP_STATUS, status=503, message="HTTP 503")
    )
    with pytest.raises(RequestError) as down:
        await crawler.fetch(SearchQuery(number="DPMX-001"))
    assert down.value.reason is FailureReason.SERVER_ERROR


@pytest.mark.asyncio
async def test_direct_200_site_404_page_is_a_miss() -> None:
    crawler, _ = _crawler(200, '<html><body><section class="sect-404">404</section></body></html>')

    assert await crawler.fetch(SearchQuery(number="DPMX-001")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        "<html><body><h1>ただいまメンテナンス中です</h1></body></html>",
        "<html><body><p>18歳以上ですか?</p></body></html>",
        '<html><body><div class="bx-info"></div></body></html>',
    ],
)
async def test_direct_200_without_title_is_retryable_not_a_miss(page: str) -> None:
    crawler, _ = _crawler(200, page)

    with pytest.raises(SourceError) as info:
        await crawler.fetch(SearchQuery(number="DPMX-001"))
    assert info.value.reason is FailureReason.PARSE_ERROR


@pytest.mark.asyncio
async def test_redirect_elsewhere_is_retryable_not_a_miss() -> None:
    crawler, web = _crawler(302)
    web.request.return_value.headers = {"Location": "https://www.mousouzoku-av.com/maintenance.html"}

    with pytest.raises(SourceError) as info:
        await crawler.fetch(SearchQuery(number="DPMX-001"))
    assert info.value.reason is FailureReason.PARSE_ERROR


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
        # r18dev 只见到 AVS collector's 的 8 部 GANA, 但 GANA 实为 mgstage 素人系 (200GANA, ナンパTV) 的大系列;
        # 省略开头数字段的 GANA-xxxx 会被当成有码片, 收进表就会去妄想族取同号的另一部.
        ("GANA-2950", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web = _crawler(200)

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_trailer_is_the_dmm_mp4_in_data_movie_path() -> None:
    """试看动画取 ``data-movie-path`` (DMM 的 mp4 文件地址). ``avsa001_trailer.html`` 是手作的最小页面, 题名与人名架空."""
    web = AsyncMock()
    html = (FIXTURES / "avsa001_trailer.html").read_text(encoding="utf-8")
    web.request.return_value = SimpleNamespace(
        status_code=200, text=html, content=html.encode("utf-8"), url=URL, headers={"Content-Type": "text/html"}
    )
    crawler = MousouzokuCrawler(HttpClient(web=web))

    result = await crawler.fetch(SearchQuery(number="AVSA-001"))

    assert result is not None
    assert result.number == "AVSA-001"
    assert result.trailer_urls == ["https://cc3001.dmm.co.jp/litevideo/freepv/a/avs/avsa001/avsa001_dm_w.mp4"]


@pytest.mark.asyncio
async def test_page_with_other_number_is_rejected() -> None:
    """页面自报的品番 (``33dpmx001`` 去掉数字前缀) 与地址里的品番不一致时是未命中."""
    crawler, _ = _crawler(200, (FIXTURES / "dpmx001.html").read_text(encoding="utf-8"))

    assert await crawler.fetch(SearchQuery(number="DPMX-002")) is None


@pytest.mark.asyncio
async def test_page_without_number_field_is_rejected() -> None:
    page = (FIXTURES / "dpmx001.html").read_text(encoding="utf-8").replace("33dpmx001", "")
    crawler, _ = _crawler(200, page)

    assert await crawler.fetch(SearchQuery(number="DPMX-001")) is None


@pytest.mark.asyncio
async def test_m3_detail_page_is_captured_with_the_request_client() -> None:
    """M3: ``client.request`` 取的详情页要显式交给截取器 (它绕开了 get_html)."""
    from amane.crawlers.http import collect_details

    html = (FIXTURES / "dpmx001.html").read_text(encoding="utf-8")
    crawler, _web = _crawler(200, html)
    with collect_details() as capture:
        assert await crawler.fetch(SearchQuery(number="DPMX-001")) is not None
    assert [(p.method, p.url, p.http_status, p.body) for p in capture.pages] == [("GET", URL, 200, html.encode())]
