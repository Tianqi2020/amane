"""Q333 (清单 E-15): 站点维护页 / 服务器出错页 (HTTP 200) 是暂时失败, 不能当「这个站没有这部片」; 质询页与 403 同理.

通用守卫: 遍历影片来源注册表, 凡是取页经 ``get_html`` 的来源, 拿到这类页面都必须抛暂时失败 (记进来源缺口, 界面可见, 允许重试).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import amane.crawlers.factory  # noqa: F401  导入即注册全部来源
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.registry import registry
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError, classify_block

_MISS = (FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA)


def _page(title: str, body: str = "<p>しばらくしてからお試しください</p>") -> str:
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>"


MAINTENANCE = [
    "メンテナンス中",
    "ただいまメンテナンス中です",
    "システムメンテナンスのお知らせ | 某サイト",
    "503 Service Unavailable",
    "502 Bad Gateway",
    "504 Gateway Time-out",
    "Site Maintenance",
    "系统维护中",
]


@pytest.mark.parametrize("title", MAINTENANCE)
def test_q333_maintenance_title_is_a_block_page(title: str) -> None:
    assert classify_block(_page(title)) is FailureReason.SERVER_ERROR


@pytest.mark.parametrize(
    "title",
    [
        "美人エステのメンテナンス 葵つかさ ABC-123",
        "ABC-123 メンテナンス中に誘惑する人妻",
        "メンテナンス業者 | 某サイト",
        "503 人の素人",
    ],
)
def test_q333_work_titles_are_not_block_pages(title: str) -> None:
    assert classify_block(_page(title)) is None


#: 番号要符合各站的写法; 这里列出的是经 get_html 取页的来源 (按番号能拼出检索 / 详情请求).
SITES = {
    "dahlia": "DLDSS-123",
    "faleno": "FSDSS-123",
    "getchu": "ABC-123",
    "gloryquest": "GVH-123",
    "hmv": "ABC-123",
    "heyzo": "HEYZO-1234",
    "deeps": "DVRT-123",
    "kin8": "KIN8-1234",
    "caribbeancom": "010122-001",
    "h4610": "H4610-ki220101",
    "mgstage": "300MIUM-001",
    "nagae": "NSPS-123",
    "xcity": "ABC-123",
    "freejavbt": "ABC-123",
    "javbus": "ABC-123",
    "iqqtv": "ABC-123",
    "jav321": "ABC-123",
    "javdb": "ABC-123",
    "fc2": "FC2-1234567",
    "fc2club": "FC2-1234567",
}


def _web(page: str) -> AsyncMock:
    web = AsyncMock()
    web.get_text.return_value = page
    web.post_text.return_value = page
    web.request.return_value = SimpleNamespace(
        status_code=200, text=page, content=page.encode(), headers={"set-cookie": "a=1"}, url=""
    )
    return web


async def _outcome(site: str, web: AsyncMock) -> None:
    crawler = registry.get(site)
    assert crawler is not None
    with pytest.raises(SourceError) as raised:
        await crawler(HttpClient(web=web)).fetch(SearchQuery(number=SITES[site]))
    assert raised.value.reason not in _MISS


@pytest.mark.asyncio
@pytest.mark.parametrize("site", sorted(SITES))
async def test_q333_maintenance_page_is_not_a_miss(site: str) -> None:
    await _outcome(site, _web(_page("メンテナンス中")))


@pytest.mark.asyncio
@pytest.mark.parametrize("site", sorted(SITES))
async def test_q333_challenge_page_is_not_a_miss(site: str) -> None:
    await _outcome(site, _web(_page("Just a moment...", "<script>window._cf_chl_opt={}</script>cloudflare")))


@pytest.mark.asyncio
@pytest.mark.parametrize("site", sorted(SITES))
async def test_q333_forbidden_is_not_a_miss(site: str) -> None:
    web = AsyncMock()
    error = RequestError(
        "https://example.invalid/",
        RequestFailure(kind=FailureKind.HTTP_STATUS, status=403, message="forbidden", body=b"forbidden"),
    )
    web.get_text.side_effect = error
    web.post_text.side_effect = error
    web.request.side_effect = error
    await _outcome(site, web)
