"""(fork) javdb 改版后的预告: 详情页只给取地址的接口, 另请求一次 (假应答, 不连网)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.crawlers.sites.javdb import JavDBCrawler, preview_video_url
from amane.handlers.javdb_preview import carry_preview_mark, javdb_preview
from amane.media import trailer_fallback
from amane.net.errors import FailureKind, RequestError, RequestFailure

DETAIL = "https://javdb.com/v/abc?locale=zh"
PAGE = (
    '<html><div id="preview-video-box"><video data-movie-detail-target="previewVideo" '
    'data-url="/v/abc/preview_url?pt=t0k"></video></div></html>'
)
VIDEO = "https://v.example.test/abc.mp4?sign=1"


class _Client:
    def __init__(self, answer: Any, page: str = PAGE) -> None:
        self.answer, self.page = answer, page
        self.requests: list[tuple[str, dict[str, str]]] = []

    access_gate = None

    def login_circuit_open(self) -> bool:
        return False

    async def get_html(self, url: str, **_kwargs: object) -> str:
        self.requests.append((url, {}))
        return self.page

    async def get_json(self, url: str, *, headers: dict[str, str], **_kwargs: object) -> Any:
        self.requests.append((url, headers))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def __getattr__(self, name: str) -> Any:  # 总闸用到的其它方法: 一律放行
        return lambda *args, **kwargs: None


def _crawler(client: _Client) -> JavDBCrawler:
    crawler = JavDBCrawler.__new__(JavDBCrawler)
    crawler.client = cast(Any, client)
    crawler.base_url = "https://javdb.com"
    crawler.cookies = {}
    crawler.config = cast(Any, SimpleNamespace(cookie="", cookie_expires=None))
    return crawler


@pytest.mark.asyncio
async def test_address_comes_from_a_second_request() -> None:
    client = _Client({"ok": True, "data": {"url": VIDEO}})
    assert await _crawler(client).preview_trailer(DETAIL) == (VIDEO, "")
    (page, _), (api, headers) = client.requests
    assert page == DETAIL and api == "https://javdb.com/v/abc/preview_url?pt=t0k"
    assert headers["X-Requested-With"] == "XMLHttpRequest" and headers["Referer"] == DETAIL


@pytest.mark.asyncio
async def test_login_required_and_odd_answers_mean_none() -> None:
    refused = RequestError(DETAIL, RequestFailure(kind=FailureKind.HTTP_STATUS, status=401, message="HTTP 401"))
    assert await _crawler(_Client(refused)).preview_trailer(DETAIL) == (None, "login_required")
    assert await _crawler(_Client({"ok": False, "login_required": True})).preview_trailer(DETAIL) == (
        None,
        "login_required",
    )
    url, reason = await _crawler(_Client({"ok": True, "html": "x"})).preview_trailer(DETAIL)
    assert url is None and reason.startswith("unrecognized")
    assert await _crawler(_Client({}, "<html></html>")).preview_trailer(DETAIL) == (None, "no_preview_box")
    assert preview_video_url(["//cdn.test/a.m3u8"]) == "https://cdn.test/a.m3u8"


@pytest.mark.parametrize(
    ("value", "shape"),
    [
        ("", "str scheme=none host=none ext=none query=no len=0"),
        (None, "NoneType"),
        (
            "https://v.example.test/play/s3cretpath?sign=s3cret",
            "str scheme=https host=v.example.test ext=none query=yes len=50",
        ),
        ("play/abc.webm", "str scheme=none host=none ext=.webm query=no len=13"),
    ],
)
@pytest.mark.asyncio
async def test_unrecognized_address_reports_its_shape_only(value: str | None, shape: str) -> None:
    url, reason = await _crawler(_Client({"url": value})).preview_trailer(DETAIL)
    assert url is None and reason == f"unrecognized: url (url: {shape})"
    assert "s3cret" not in reason


@pytest.mark.asyncio
async def test_site_relative_video_path_is_joined() -> None:
    client = _Client({"data": {"url": "/media/abc.m3u8?sign=1"}})
    assert await _crawler(client).preview_trailer(DETAIL) == ("https://javdb.com/media/abc.m3u8?sign=1", "")
    assert preview_video_url("/media/abc.webm", "https://javdb.com") is None
    assert preview_video_url("media/abc.mp4", "https://javdb.com") is None


@pytest.mark.asyncio
async def test_switch_off_records_the_address_only(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client({"url": VIDEO})
    crawler = _crawler(client)

    class _Factory:
        async def get_crawlers(self, names: object) -> dict[str, Any]:
            return {"javdb": crawler}

    metadata = AggregatedMetadata(number="ABC-123")
    raw: dict[str, dict] = {"javdb": {"source_url": DETAIL}}
    result = AggregateResult(metadata=metadata, field_sources={}, failed_sites=[], sites_queried=[], raw=raw, log="")
    monkeypatch.setattr(trailer_fallback, "USE_JAVDB_WHEN_ONLY", False)
    assert await javdb_preview(cast(Any, _Factory()), result)() is None
    assert raw["javdb"]["_preview"]["url"] == VIDEO and "trailer_urls" not in raw["javdb"]
    asked = len(client.requests)
    assert await javdb_preview(cast(Any, _Factory()), result)() is None
    assert len(client.requests) == asked  # 记过地址, 不用时不再问
    monkeypatch.setattr(trailer_fallback, "USE_JAVDB_WHEN_ONLY", True)
    assert await javdb_preview(cast(Any, _Factory()), result)() == VIDEO
    assert raw["javdb"]["trailer_urls"] == [VIDEO]
    # 快照里来源原有的地址不覆盖
    raw["javdb"]["trailer_urls"] = ["https://v.example.test/old.mp4"]
    assert await javdb_preview(cast(Any, _Factory()), result)() == VIDEO
    assert raw["javdb"]["trailer_urls"] == ["https://v.example.test/old.mp4", VIDEO]


def test_preview_mark_follows_the_same_detail_page_only() -> None:
    mark = {"at": "2026-12-27T00:00:00+00:00", "url": None, "reason": "no_preview_box"}
    stored = {"javdb": {"source_url": DETAIL, "_preview": mark}}
    same: dict[str, dict] = {"javdb": {"source_url": DETAIL}}
    other: dict[str, dict] = {"javdb": {"source_url": "https://javdb.com/v/zzz?locale=zh"}}
    carry_preview_mark(same, stored)
    carry_preview_mark(other, stored)
    assert same["javdb"]["_preview"] == mark and "_preview" not in other["javdb"]
