"""质询记忆重探: 记忆期间每隔一段时间放一个请求直连试探; 有可复用 clearance 时不探; 0 关闭."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import SiteConfig
from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName
from amane.net.challenge import ChallengeMemory
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure

_URL = "https://www.minnano-av.com/search_result.php"


def _challenge() -> RequestError:
    return RequestError(
        _URL,
        RequestFailure(
            kind=FailureKind.HTTP_STATUS,
            status=403,
            message="HTTP 403",
            body=b"<script>window._cf_chl_opt={cvId:'3'}</script>",
            reason=FailureReason.CLOUDFLARE_CHALLENGE,
        ),
    )


def _browser(*, clearance: bool = False) -> Any:
    browser = AsyncMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.SOLVER,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.has_clearance = MagicMock(return_value=clearance)
    browser.get_page.return_value = ("<html>rendered</html>", None)
    return browser


def _setup(reprobe_s: float, *, clearance: bool = False):
    now = [0.0]
    memory = ChallengeMemory(reprobe_s=reprobe_s, clock=lambda: now[0])
    web = AsyncMock()
    browser = _browser(clearance=clearance)
    view = HttpClient(web=web, browser=browser, browser_required=memory).for_source("minnano", SiteConfig())
    return now, memory, web, browser, view


@pytest.mark.asyncio
async def test_probe_clears_memory_when_direct_works():
    now, memory, web, browser, view = _setup(600.0)
    web.get_text.side_effect = _challenge()
    await view.get_html(_URL)  # 被拦 -> 渲染并记忆
    assert "minnano" in memory
    web.get_text.side_effect = None
    web.get_text.return_value = "<html>direct</html>"
    await view.get_html(_URL)  # 未到间隔: 仍渲染
    assert web.get_text.await_count == 1
    now[0] = 601.0
    assert await view.get_html(_URL) == "<html>direct</html>"  # 到期: 直连试探
    assert "minnano" not in memory
    assert await view.get_html(_URL) == "<html>direct</html>"
    assert browser.get_page.await_count == 2  # 首次升级 + 未到间隔那次


@pytest.mark.asyncio
async def test_probe_challenged_again_renders_and_renews_memory():
    now, _memory, web, _browser_mock, view = _setup(600.0)
    web.get_text.side_effect = _challenge()
    await view.get_html(_URL)
    now[0] = 601.0
    assert await view.get_html(_URL) == "<html>rendered</html>"
    assert web.get_text.await_count == 2
    await view.get_html(_URL)  # 下一次重探在 600 秒之后
    assert web.get_text.await_count == 2


@pytest.mark.asyncio
async def test_no_probe_when_clearance_is_held():
    now, _memory, web, _browser_mock, view = _setup(600.0, clearance=True)
    web.get_text.side_effect = _challenge()
    await view.get_html(_URL)
    now[0] = 5000.0
    await view.get_html(_URL)
    assert web.get_text.await_count == 1


@pytest.mark.asyncio
async def test_reprobe_zero_disables():
    now, _memory, web, _browser_mock, view = _setup(0.0)
    web.get_text.side_effect = _challenge()
    await view.get_html(_URL)
    now[0] = 5000.0
    await view.get_html(_URL)
    assert web.get_text.await_count == 1


def test_probe_due_releases_one_request_per_interval():
    now = [0.0]
    memory = ChallengeMemory(reprobe_s=10.0, clock=lambda: now[0])
    memory.add("a")
    assert not memory.probe_due("a")
    now[0] = 10.0
    assert memory.probe_due("a")
    assert not memory.probe_due("a")
    assert not memory.probe_due("missing")
