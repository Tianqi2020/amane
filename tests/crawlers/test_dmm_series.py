"""DMM 系列清单: 系列 ID 查询与按系列列作品 (响应用 fixture, 不联网)."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.dmm_api import SERIES_PAGE_SIZE
from amane.net.errors import FailureReason, SourceError

FIXTURE = Path(__file__).parent / "fixtures" / "dmm_series_works.json"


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
