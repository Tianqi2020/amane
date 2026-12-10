"""javdb 搜索: 按页面结构区分「登录墙」「无命中」「有命中」(影片刮削与演员刮削共用 ``reject_login_page``).

登录墙与有命中页取自真实抓取 (去掉 token); 无命中页由有命中页去掉条目、保留结果容器与导航登录弹窗合成
(登录后才能看到真正的无命中页, 无法在线取得).
"""

from __future__ import annotations

import gzip
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from parsel import Selector

from amane.crawlers.actor.sites.javdb import JavDBActorCrawler
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.javdb import reject_login_page
from amane.net.errors import FailureReason, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "javdb"
URL = "https://javdb.com/search?q=x&f=actor&locale=zh"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _no_hit_page() -> str:
    """有结果容器、没有任何演员条目, 导航里仍带登录弹窗."""
    text = re.sub(r'<div class="box actor-box">.*?</div>\s*</div>', "", _page("actor_search_hit"), flags=re.DOTALL)
    assert "actor-box" not in text
    assert 'id="actors"' in text and "/auth/signin" in text
    return text


def test_real_login_wall_is_login_required() -> None:
    with pytest.raises(SourceError) as exc:
        reject_login_page(Selector(text=_page("actor_search_login_wall")), url=URL)
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED


def test_hit_page_passes() -> None:
    reject_login_page(Selector(text=_page("actor_search_hit")), url=URL)


def test_no_hit_page_with_login_popup_is_not_login_required() -> None:
    reject_login_page(Selector(text=_no_hit_page()), url=URL)


def _crawler(text: str) -> JavDBActorCrawler:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = text
    return JavDBActorCrawler(client=client)


@pytest.mark.asyncio
async def test_actor_search_no_hit_is_a_miss_not_a_wall() -> None:
    assert await _crawler(_no_hit_page())._search("沙月恵奈") is None


@pytest.mark.asyncio
async def test_actor_search_wall_raises_login_required() -> None:
    with pytest.raises(SourceError) as exc:
        await _crawler(_page("actor_search_login_wall"))._search("沙月恵奈")
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED


@pytest.mark.asyncio
async def test_actor_search_hit_returns_detail_url() -> None:
    url = await _crawler(_page("actor_search_hit"))._search("沙月恵奈")
    assert url is not None and url.endswith("/actors/zKKN7")


def _wall_with_container() -> str:
    """整页登录表单与结果容器同时出现: 表单优先, 仍是登录墙."""
    text = _page("actor_search_login_wall").replace("</body>", '<div id="actors" class="actors"></div></body>')
    assert 'id="actors"' in text
    return text


def test_whole_page_login_form_wins_over_result_container() -> None:
    with pytest.raises(SourceError) as exc:
        reject_login_page(Selector(text=_wall_with_container()), url=URL)
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED


@pytest.mark.asyncio
async def test_actor_search_wall_with_container_still_login_required() -> None:
    with pytest.raises(SourceError) as exc:
        await _crawler(_wall_with_container())._search("x")
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED


@pytest.mark.asyncio
async def test_actor_detail_page_wall_is_login_required() -> None:
    with pytest.raises(SourceError) as exc:
        await _crawler(_page("actor_search_login_wall"))._scrape("https://javdb.com/actors/zKKN7")
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED


@pytest.mark.asyncio
async def test_film_detail_and_search_wall_is_login_required() -> None:
    from amane.crawlers.sites.javdb import JavDBCrawler

    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _page("actor_search_login_wall")
    with pytest.raises(SourceError) as exc:
        await JavDBCrawler(client=client)._scrape("https://javdb.com/v/abc")
    assert exc.value.reason is FailureReason.LOGIN_REQUIRED
