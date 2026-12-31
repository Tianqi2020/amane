"""操作者判定与上下文: 脚本不带头不记成 ``ui``; 请求结束即作废; 并发请求互不串."""

import asyncio
from urllib.parse import quote

import pytest

from amane.operator_context import as_operator, as_task, classify, current_operator, or_current

_BROWSER = {"Origin": "http://localhost:8000", "User-Agent": "Mozilla/5.0 Chrome/140.0 Safari/537.36"}


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, "api"),
        ({"User-Agent": "python-httpx/0.28"}, "api"),
        (_BROWSER, "api"),  # Q501: 请求头自称浏览器不算界面
        ({"Sec-Fetch-Site": "same-origin"}, "api"),
        ({"origin": "http://localhost:5173"}, "api"),
        ({"sec-fetch-site": "same-origin", "sec-fetch-mode": "cors"}, "api"),
        ({**_BROWSER, "User-Agent": "Mozilla/5.0 HeadlessChrome/140.0"}, "api:browser-automation"),
        ({"User-Agent": "Playwright/1.50"}, "api:browser-automation"),
        ({"User-Agent": "Puppeteer"}, "api:browser-automation"),
        ({**_BROWSER, "User-Agent": "Mozilla/5.0 Claude/1.0"}, "api:browser-automation"),
        ({**_BROWSER, "X-Amane-Automated": "1"}, "api:browser-automation"),
        ({**_BROWSER, "X-Amane-Operator": "sync-script"}, "api:sync-script"),
        ({"X-Amane-Operator": quote("整理脚本")}, "api:整理脚本"),
        ({"X-Amane-Operator": quote("a\r\nb\x00c")}, "api:abc"),
        ({"X-Amane-Operator": "x" * 200}, "api:" + "x" * 60),
        ({"X-Amane-Operator": "Agent"}, "api:agent(自报)"),  # 应用内智能体的名字不能冒用
        ({**_BROWSER, "X-Amane-Operator": "%20"}, "api"),
    ],
)
def test_classify(headers: dict[str, str], expected: str) -> None:
    assert classify(headers) == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, "ui"),
        (_BROWSER, "ui"),
        ({**_BROWSER, "X-Amane-Automated": "1"}, "api:browser-automation"),
        ({"X-Amane-Operator": "s"}, "api:s"),
    ],
)
def test_classify_verified_ui(headers: dict[str, str], expected: str) -> None:
    assert classify(headers, ui=True) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_context_is_void_after_the_request_and_isolated_between_requests() -> None:
    release = asyncio.Event()

    async def background() -> str | None:
        await release.wait()
        return current_operator()

    async def request(name: str) -> tuple[str | None, str | None, asyncio.Task[str | None]]:
        with as_operator(name):
            before = current_operator()
            task = asyncio.create_task(background())
            await asyncio.sleep(0)
            return before, current_operator(), task

    first, second = await asyncio.gather(request("ui"), request("api:a"))
    release.set()

    assert (first[0], first[1], second[0], second[1]) == ("ui", "ui", "api:a", "api:a")
    assert (await first[2], await second[2], current_operator()) == (None, None, None)


def test_only_unnamed_values_are_replaced() -> None:
    assert (or_current("user"), or_current("manual"), or_current("system")) == ("unknown", "unknown", "system")
    with as_operator("api"):
        assert [or_current(v) for v in ("user", "manual", "system", "task:3")] == ["api", "api", "system", "task:3"]
        with as_task(7):
            assert (current_operator(), or_current("user")) == (None, "task:7")
        assert or_current("user") == "api"


@pytest.mark.asyncio(loop_scope="function")
async def test_task_number_is_void_after_the_task() -> None:
    release = asyncio.Event()

    async def late() -> str:
        await release.wait()
        return or_current("user")

    with as_task(7):
        left_over = asyncio.create_task(late())
    release.set()
    assert await left_over == "unknown"
