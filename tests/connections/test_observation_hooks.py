"""状态页的观察来源: 刮削页面里的登录标记、需要密钥的来源的请求结果、媒体服务器的连通检查."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.connections.log import KEY_INVALID, KEY_OK, LOGGED_IN, LOGGED_OUT, TRIGGER_PAGE, connection_log
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.javlibrary import JAVLIBRARY_LOGIN_PROBE
from amane.crawlers.stashbox import StashBoxClient
from amane.net.errors import FailureReason, SourceError


@pytest.fixture(autouse=True)
def _clean() -> Any:
    connection_log().reset()
    yield
    connection_log().reset()


def _client(web: AsyncMock) -> HttpClient:
    return HttpClient(
        web=web, source="javlibrary", default_cookies={"userid": "FAKE"}, login_probe=JAVLIBRARY_LOGIN_PROBE
    )


@pytest.mark.asyncio
async def test_scraped_page_login_markers_are_recorded() -> None:
    web = AsyncMock()
    web.get_text.return_value = "<title>我的帐号 - JAVLibrary</title>"
    client = _client(web)
    await client.get_html("https://www.javlibrary.com/cn/myaccount.php")
    latest = connection_log().latest("javlibrary")
    assert latest is not None and (latest.state, latest.trigger) == (LOGGED_IN, TRIGGER_PAGE)

    web.get_text.return_value = "<title>登入 - JAVLibrary</title>"
    await client.get_html("https://www.javlibrary.com/cn/myaccount.php")
    latest = connection_log().latest("javlibrary")
    assert latest is not None and latest.state == LOGGED_OUT
    assert [o.state for o in connection_log().history("javlibrary")] == [LOGGED_OUT, LOGGED_IN]


@pytest.mark.asyncio
async def test_page_without_marker_records_nothing() -> None:
    web = AsyncMock()
    web.get_text.return_value = "<html>nothing</html>"
    await _client(web).get_html("https://www.javlibrary.com/cn/")
    assert connection_log().latest("javlibrary") is None


@pytest.mark.asyncio
async def test_stashbox_key_outcomes_are_recorded() -> None:
    web = AsyncMock()
    web.post_json.return_value = {"errors": [{"message": "rate limit"}], "data": None}
    api = StashBoxClient(HttpClient(web=web), endpoint="https://x.test/graphql", api_key="K", user="u", site="stashdb")
    connection_log().reset()  # 进程级记录
    with pytest.raises(SourceError):
        await api.query_scenes({})
    assert connection_log().latest("stashdb") is None  # (fork) 带 errors 的应答不算密钥被接受

    web.post_json.return_value = {"data": {"queryScenes": {"count": 0, "scenes": []}}}
    await api.query_scenes({})
    latest = connection_log().latest("stashdb")
    assert latest is not None and latest.state == KEY_OK

    web.post_json.side_effect = SourceError(FailureReason.HTTP_ERROR, http_status=500)
    with pytest.raises(SourceError):
        await api.query_scenes({})
    latest = connection_log().latest("stashdb")
    assert latest is not None and latest.state == KEY_OK  # 500 说明不了密钥有没有问题

    web.post_json.side_effect = SourceError(FailureReason.HTTP_ERROR, http_status=401)
    with pytest.raises(SourceError):
        await api.query_scenes({})
    latest = connection_log().latest("stashdb")
    assert latest is not None and (latest.state, latest.detail) == (KEY_INVALID, "http_401")


@pytest.mark.asyncio
async def test_media_server_ping_distinguishes_auth_from_unreachable() -> None:
    import httpx2

    from amane.config import MediaServerConfig
    from amane.media_server import MediaServerAuthError, MediaServerClient, MediaServerError

    def handler(status: int):
        def respond(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/System/Info"
            return httpx2.Response(status, json={"ServerName": "x"})

        return respond

    cfg = MediaServerConfig(url="http://media.test", api_key="K")
    ok = MediaServerClient(cfg, client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler(200))))
    await ok.ping()
    denied = MediaServerClient(cfg, client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler(401))))
    with pytest.raises(MediaServerAuthError):
        await denied.ping()
    broken = MediaServerClient(cfg, client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler(500))))
    with pytest.raises(MediaServerError) as info:
        await broken.ping()
    assert not isinstance(info.value, MediaServerAuthError)
