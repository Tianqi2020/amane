"""DMM 系列清单: 系列 ID 查询与按系列列作品 (响应用 fixture, 不联网)."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.crawlers.http import HttpClient
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.dmm_api import SERIES_PAGE_SIZE
from amane.crawlers.sites.dmm_mono_series import MONO_SERIES_MAX_PAGES, MONO_SERIES_PAGE_SIZE
from amane.net.errors import FailureReason, SourceError

FIXTURE = Path(__file__).parent / "fixtures" / "dmm_series_works.json"
MONO_FIXTURES = Path(__file__).parent / "fixtures" / "dmm"
MONO_SERIES_URL = "https://www.dmm.co.jp/mono/dvd/-/list/=/article=series/id=4600001/"


def _crawler(*responses: object) -> tuple[DmmCrawler, AsyncMock]:
    client = AsyncMock(spec=HttpClient)
    client.post_json.side_effect = list(responses)
    return DmmCrawler(client), client


@pytest.mark.asyncio
async def test_series_works_maps_fixture() -> None:
    crawler, client = _crawler(json.loads(FIXTURE.read_text(encoding="utf-8")))
    works = await crawler.series_works("4592516")

    assert [w.number for w in works] == ["YMDD-454", "YMDS-220", "YMDS-219"]
    first, second, third = works
    assert first.content_id == "ymdd00454"
    assert first.title == "作品一"
    assert first.release == "2026-10-23"
    assert first.cover_url == "https://pics.dmm.co.jp/digital/video/ymdd00454/ymdd00454pl.jpg"
    assert first.actors == ["演员甲", "演员乙"]
    # 缺大图时退回中图; 缺配信日与演员时为空, 不是占位值.
    assert second.cover_url == "https://pics.dmm.co.jp/digital/video/ymds00220/ymds00220ps.jpg"
    assert second.release is None
    assert second.actors == []
    assert third.cover_url is None
    assert third.release == "2026-09-01"

    client.post_json.assert_awaited_once()
    call = client.post_json.await_args
    assert call.kwargs["headers"] == {"origin": "https://video.dmm.co.jp"}
    assert call.kwargs["json"]["variables"] == {"f": {"seriesIds": {"ids": [{"id": "4592516"}], "op": "OR"}}}
    assert f"limit: {SERIES_PAGE_SIZE}, offset: 0" in call.kwargs["json"]["query"]


def _page(first: int, count: int, total: int) -> dict:
    contents = [{"id": f"abc{i:05d}", "title": f"T{i}"} for i in range(first, first + count)]
    return {"data": {"legacySearchPPV": {"result": {"contents": contents, "pageInfo": {"totalCount": total}}}}}


@pytest.mark.asyncio
async def test_series_works_pages_until_total() -> None:
    crawler, client = _crawler(_page(1, SERIES_PAGE_SIZE, 130), _page(SERIES_PAGE_SIZE + 1, 30, 130))
    works = await crawler.series_works("1")

    assert len(works) == 130
    assert works[0].number == "ABC-1"
    assert works[-1].number == "ABC-130"
    queries = [call.kwargs["json"]["query"] for call in client.post_json.await_args_list]
    assert [f"offset: {offset}," in query for query, offset in zip(queries, (0, 100), strict=True)] == [True, True]


@pytest.mark.asyncio
async def test_series_works_stops_on_empty_page() -> None:
    """totalCount 虚高时, 空页即止, 不会无限翻页."""
    crawler, client = _crawler(_page(1, 2, 500), _page(1, 0, 500))
    assert len(await crawler.series_works("1")) == 2
    assert client.post_json.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"errors": [{"message": "bad filter"}], "data": None}, FailureReason.API_ERROR),
        ({"data": {"legacySearchPPV": None}}, FailureReason.PARSE_ERROR),
        ({"data": {"legacySearchPPV": {"result": {"contents": [{"title": "无 id"}]}}}}, FailureReason.PARSE_ERROR),
    ],
)
async def test_series_works_rejects_bad_responses(response: object, reason: FailureReason) -> None:
    """GraphQL 报错或形状不符必须抛错, 不能当成「系列没有作品」."""
    crawler, _ = _crawler(response)
    with pytest.raises(SourceError) as exc:
        await crawler.series_works("1")
    assert exc.value.reason is reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"data": {"ppvContent": {"series": {"id": "4592516", "name": "系列名"}}}}, ("4592516", "系列名")),
        ({"data": {"ppvContent": {"series": None}}}, None),
        ({"data": {"ppvContent": None}}, None),
        ({"data": {"ppvContent": {"series": {"id": None, "name": "无 ID"}}}}, None),
    ],
)
async def test_series_of_content(response: object, expected: tuple[str, str] | None) -> None:
    crawler, client = _crawler(response)
    found = await crawler.series_of_content("ymdd00454")
    assert (None if found is None else (found.id, found.name)) == expected
    assert client.post_json.await_args.kwargs["json"]["variables"] == {"id": "ymdd00454"}


@pytest.mark.asyncio
async def test_series_of_content_graphql_error() -> None:
    crawler, _ = _crawler({"errors": [{"message": "boom"}]})
    with pytest.raises(SourceError) as exc:
        await crawler.series_of_content("x")
    assert exc.value.reason is FailureReason.API_ERROR


@pytest.mark.asyncio
async def test_digital_scrape_records_series_id() -> None:
    """刮削结果带 DMM 系列 ID, 随 raw 快照落库, 系列补全据此免查询."""
    response = {
        "data": {"ppvContent": {"title": "T", "series": {"id": "4592516", "name": "系列名"}}},
    }
    crawler, _ = _crawler(response, {"data": {"ppvContent": {"title": "T"}}})
    with_series = await crawler._scrape("https://video.dmm.co.jp/av/content/?id=ymdd00454")
    without_series = await crawler._scrape("https://video.dmm.co.jp/av/content/?id=ymdd00454")
    assert with_series is not None and without_series is not None
    assert (with_series.series, with_series.series_id) == ("系列名", "4592516")
    assert (without_series.series, without_series.series_id) == (None, None)


# --- (fork) 通販柜台的系列 ---


def _html_crawler(*responses: str | Exception) -> tuple[DmmCrawler, AsyncMock]:
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = list(responses)
    return DmmCrawler(client), client


def _mono_page(first: int, count: int, total: int | None) -> str:
    header = "" if total is None else f'<div class="list-boxcaptside list-boxpagenation"><p>{total}タイトル中</p></div>'
    rows = "".join(
        f'<li><p class="tmb"><a href="https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc{i:03d}/">'
        f'<span class="txt">T{i}</span></a></p></li>'
        for i in range(first, first + count)
    )
    return f'<html><body>{header}<ul id="list">{rows}</ul></body></html>'


@pytest.mark.asyncio
async def test_mono_series_works_maps_list_page() -> None:
    """一览页的商品换成番号; 同号的 DVD 行排在蓝光 / 按需刻录行前, 标题去掉格式尾注, 截断的演员名不收."""
    crawler, client = _html_crawler((MONO_FIXTURES / "mono_series_list.html").read_text(encoding="utf-8"))
    works = await crawler.mono_series_works("4600001")

    assert [(w.number, w.content_id) for w in works] == [
        ("ABC-001", "abc001"),
        ("ABC-001", "abc001bod"),
        ("XYZ-012", "h_0066xyz012dod"),
    ]
    assert [w.title for w in works] == ["作品一 演员甲", "作品一 演员甲", "作品二"]
    assert works[0].cover_url == "https://pics.dmm.co.jp/mono/movie/adult/abc001/abc001ps.jpg"
    assert [w.actors for w in works] == [["演员甲"], ["演员甲"], ["演员乙"]]
    # 一览页不给发售日与剧照.
    assert {(w.release, len(w.still_sets)) for w in works} == {(None, 0)}
    client.get_html.assert_awaited_once_with(MONO_SERIES_URL, cookies={"age_check_done": "1"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pages", "expected_works", "expected_calls"),
    [
        pytest.param(
            [(1, MONO_SERIES_PAGE_SIZE, 125), (121, 5, 125)], MONO_SERIES_PAGE_SIZE + 5, 2, id="last-page-short"
        ),
        pytest.param([(1, MONO_SERIES_PAGE_SIZE, MONO_SERIES_PAGE_SIZE)], MONO_SERIES_PAGE_SIZE, 1, id="total-reached"),
        pytest.param(
            [(1, MONO_SERIES_PAGE_SIZE, None), (1, 0, None)], MONO_SERIES_PAGE_SIZE, 2, id="no-total-stops-on-empty"
        ),
        pytest.param([(1, 0, 0)], 0, 1, id="empty-series"),
        pytest.param(
            [(1, MONO_SERIES_PAGE_SIZE, None)] * MONO_SERIES_MAX_PAGES,
            MONO_SERIES_PAGE_SIZE * MONO_SERIES_MAX_PAGES,
            MONO_SERIES_MAX_PAGES,
            id="page-cap",
        ),
    ],
)
async def test_mono_series_works_pages(
    pages: list[tuple[int, int, int | None]], expected_works: int, expected_calls: int
) -> None:
    crawler, client = _html_crawler(*(_mono_page(*page) for page in pages))
    works = await crawler.mono_series_works("4600001")

    assert len(works) == expected_works
    urls = [call.args[0] for call in client.get_html.await_args_list]
    assert len(urls) == expected_calls
    assert urls[1:] == [f"{MONO_SERIES_URL}page={n}/" for n in range(2, expected_calls + 1)]


@pytest.mark.asyncio
async def test_mono_series_page_cap_is_logged() -> None:
    """(fork) 翻到页数上限还没取全要记下来."""
    pages = [_mono_page(1, MONO_SERIES_PAGE_SIZE, None)] * MONO_SERIES_MAX_PAGES
    crawler, _ = _html_crawler(*pages)

    with capture_logs() as logs:
        await crawler.mono_series_works("4600001")

    assert any(e["event"] == "mono series truncated" for e in logs)


@pytest.mark.asyncio
async def test_mono_series_works_keeps_the_pages_before_a_missing_one() -> None:
    """只有第一页的 404 表示系列页不存在; 后面的页 404 是翻过了最后一页."""
    missing = SourceError(FailureReason.NOT_FOUND, http_status=404)
    crawler, _ = _html_crawler(_mono_page(1, MONO_SERIES_PAGE_SIZE, None), missing)
    assert len(await crawler.mono_series_works("4600001")) == MONO_SERIES_PAGE_SIZE

    crawler, _ = _html_crawler(missing)
    with pytest.raises(SourceError) as exc:
        await crawler.mono_series_works("4600001")
    assert exc.value.reason is FailureReason.NOT_FOUND


@pytest.mark.asyncio
async def test_mono_series_works_request_failure_raises() -> None:
    """请求失败要抛错, 不能当成「系列没有作品」."""
    crawler, _ = _html_crawler(SourceError(FailureReason.NETWORK, detail="连不上"))
    with pytest.raises(SourceError) as exc:
        await crawler.mono_series_works("4600001")
    assert exc.value.reason is FailureReason.NETWORK


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        pytest.param(
            (MONO_FIXTURES / "mono_detail_series.html").read_text(encoding="utf-8"), ("4600001", "系列甲"), id="table"
        ),
        pytest.param(
            '<div id="single-column"><dl><dt>シリーズ</dt><dd><span class="content-detail__text">'
            '<a href="/monthly/premium/-/list/=/article=series/id=42/">新版系列</a></span></dd></dl></div>',
            ("42", "新版系列"),
            id="dl-layout",
        ),
        pytest.param(
            "<table><tr><td>シリーズ：</td><td>----</td></tr></table>"
            '<a href="https://www.dmm.co.jp/mono/dvd/-/series/=/sort=ranking/">シリーズ一覧</a>',
            None,
            id="no-series",
        ),
        pytest.param(SourceError(FailureReason.NOT_FOUND, http_status=404), None, id="not-found"),
    ],
)
async def test_mono_series_of(response: str | Exception, expected: tuple[str, str] | None) -> None:
    crawler, client = _html_crawler(response)
    found = await crawler.mono_series_of("abc001")
    assert (None if found is None else (found.id, found.name)) == expected
    assert client.get_html.await_args.args[0] == "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc001/"


@pytest.mark.asyncio
async def test_mono_series_of_other_failures_raise() -> None:
    crawler, _ = _html_crawler(SourceError(FailureReason.TIMEOUT, detail="超时"))
    with pytest.raises(SourceError) as exc:
        await crawler.mono_series_of("abc001")
    assert exc.value.reason is FailureReason.TIMEOUT
