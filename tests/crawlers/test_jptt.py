"""(fork) JPTT 只补封面: 详情页按番号直达, 页面 番號 核对, 只取女优与封面 (标题 / 简介 / 时长 / 标签都不取).

夹具是按站点页面结构 (2026-12-20 核对) 写的中性页面, 不含真实片名与人名; 网络一律假通道.
"""

from __future__ import annotations

from collections.abc import Mapping
from unittest.mock import AsyncMock

import pytest

from amane.config import ScrapingConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.jptt import JpttCrawler
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

BASE = "https://jptt.tv"


def _page(number: str, actors: tuple[str, ...], cover: str | None) -> str:
    links = " ".join(f'<a href="/actor?id={i}" onclick="g_into()">{name}</a>' for i, name in enumerate(actors))
    og = f'<meta property="og:image" content="{cover}">' if cover is not None else ""
    return f"""<html><head><meta property="og:title" content="改写的标题">{og}
<script type="application/ld+json">{{"@type":"VideoObject","duration":"PT2H2M14S"}}</script></head>
<body><ul>
<li class="nav-list"><a href="/actor_list">女優一覽</a><ul><li><a href="/actor?id=9">导航里的人</a></li></ul></li>
<li class="my-2">番號：<span>{number}</span></li>
<li class="my-2">女優： {links} </li>
<li class="my-2">標籤： <a href="/tag_list?tid=1">标签甲</a></li>
</ul></body></html>"""


def _error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _crawler(pages: Mapping[str, str | RequestError]) -> tuple[JpttCrawler, list[str]]:
    requested: list[str] = []

    async def get_text(url: str, **_: object) -> str:
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return JpttCrawler(HttpClient(web=web)), requested


def test_profile_is_a_cover_only_rescue_source() -> None:
    profile = JpttCrawler.profile()
    assert SourceTrait.RESCUE in profile.traits
    assert profile.rescue_fields == frozenset({MetadataField.THUMB_URLS})


@pytest.mark.parametrize("content_type", list(ContentType))
def test_default_routes(content_type: ContentType) -> None:
    scraping = ScrapingConfig()
    rescue = [str(s) for s in scraping.rescue_routes.get(content_type, [])]
    assert ("jptt" in rescue) is (content_type is ContentType.CENSORED)
    if content_type is ContentType.CENSORED:
        assert rescue.index("jptt") == rescue.index("jav321") + 1
    assert "jptt" not in [str(s) for s in scraping.content_routes.get(content_type, [])]
    assert ScrapingConfig().site_config[SiteName.JPTT].use_proxy is False


@pytest.mark.parametrize(
    ("actors", "cover", "want_actors", "want_thumbs"),
    [
        # 封面去掉缓存时间戳查询串; 只取 番號 / 女優 栏, 导航里的演员链接不算
        (
            ("演员甲",),
            f"{BASE}/storage/cover/1/101.jpg?1797714867",
            ["演员甲"],
            [f"{BASE}/storage/cover/1/101.jpg"],
        ),
        (("演员甲", "演员乙"), "/storage/cover/1/102.jpg", ["演员甲", "演员乙"], [f"{BASE}/storage/cover/1/102.jpg"]),
        ((), None, [], []),  # 没有女优栏链接、没有封面: 照样返回 (身份核对比不出, 由第三段丢弃)
    ],
)
@pytest.mark.asyncio
async def test_detail_page(
    actors: tuple[str, ...], cover: str | None, want_actors: list[str], want_thumbs: list[str]
) -> None:
    url = f"{BASE}/video/ABC-123"
    crawler, requested = _crawler({url: _page("ABC-123", actors, cover)})

    result = await crawler.fetch(SearchQuery(number="ABC-123"))

    assert requested == [url]  # 一部片 1 次请求, 不检索
    assert result == MediaMetadata(
        number="ABC-123",
        actors=[FilmActor(name=name, gender=ActorGender.FEMALE) for name in want_actors],
        thumb_urls=want_thumbs,
        source_url=url,
    )
    assert result is not None and result.title is None and result.runtime is None and not result.tags


@pytest.mark.parametrize("page_number", ["ABC-124", ""])
@pytest.mark.asyncio
async def test_page_number_must_match_the_query(page_number: str) -> None:
    url = f"{BASE}/video/ABC-123"
    crawler, _ = _crawler({url: _page(page_number, ("演员甲",), f"{BASE}/storage/cover/1/101.jpg")})
    assert await crawler.fetch(SearchQuery(number="ABC-123")) is None


@pytest.mark.parametrize(("status", "reason"), [(404, FailureReason.NOT_FOUND), (500, FailureReason.SERVER_ERROR)])
@pytest.mark.asyncio
async def test_http_errors_surface_with_their_reason(status: int, reason: FailureReason) -> None:
    """404 是「站内没有」(引擎记 not_found, 不算失败站); 其它状态照常冒泡成站点失败."""
    url = f"{BASE}/video/ABC-123"
    crawler, _ = _crawler({url: _error(url, status)})
    with pytest.raises(SourceError) as caught:
        await crawler.fetch(SearchQuery(number="ABC-123"))
    assert caught.value.reason is reason
