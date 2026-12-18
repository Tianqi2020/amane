"""ForumBrowser: 假页面 / 假浏览器上下文, 不启动任何真实浏览器、不访问外站."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from parsel import Selector

from amane.enums import ForumWindowMode
from amane.forum.browser import CHALLENGE_POLL_S, CHALLENGE_WAIT_S, ForumBrowser
from amane.forum.errors import ForumStopped, ItemFailed, StopReason
from amane.forum.gateway import MAX_ATTACHMENT_BYTES
from amane.forum.hub import ForumHub
from amane.forum.profile import ForumLaunchOptions

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")

BASE = "https://forum.invalid"
SEARCH_HTML = """<div class="search-results" aria-busy="false"><article class="thread-row">
<a class="thread-board" href="/boards/b1">版</a><a class="resource-title" href="/resources/r1">SSIS-961</a></article></div>"""
RESOURCE_HTML = """<section id="thread-attachments"><div class="attach-quota"><span>本版今日剩餘</span><b>5 次</b></div>
<article class="attachment" data-slot-id="s1">
<span class="file-name">a.zip</span><div class="file-meta"><span>1 KB</span></div>
<div class="file-get"><button><span>按次數下載</span></button></div><div class="price-tiers"><strong>額度免費</strong><s>4 點</s></div></article></section>
<ol><li class="breadcrumb-item"><a href="/boards/b1">版</a></li></ol>"""
PAID_HTML = """<section id="thread-attachments"><article class="attachment" data-slot-id="s1">
<span class="file-name">a.txt</span><div class="file-meta"><span>262 B</span><span>原價 <s>8</s></span></div>
<div class="file-get"><button><span>4 點下載</span></button></div></article></section>"""
WALLET_HTML = '"wallet?downloads=1":{"pools":[{"name":"p","used":1,"boards":[{"board_id":"b1","board_name":"版","daily_limit":55}]}]}'


class FakeDownload:
    def __init__(self, name: str, data: bytes) -> None:
        self.suggested_filename = name
        self._data = data

    async def save_as(self, path: str) -> None:
        from pathlib import Path as P  # 测试里写文件

        P(path).write_bytes(self._data)


class _Pending:
    def __init__(self, download: FakeDownload) -> None:
        self._download = download

    @property
    async def value(self) -> FakeDownload:
        return self._download


class FakePage:
    def __init__(self, pages: dict[str, Any], *, titles: list[str] | None = None) -> None:
        self.pages = pages  # 值为列表时: 每次 goto 取第一个, 只剩一个时一直用它
        self.url_suffix = ""  # goto 之后 url 末尾追加 (模拟 ?__cf_chl_rt_tk=...)
        self.wallet_wait_timeouts = 0  # 前 N 次等会员数据超时
        self.url = BASE + "/"
        self.titles = titles or ["論壇"]
        self.title_calls = 0
        self.goto_urls: list[str] = []
        self.clicks: list[str] = []
        self.member: dict[str, Any] = {"status": 200, "challenge": False, "body": {"id": "u1"}}
        self.download = FakeDownload("../../evil.zip", b"zipdata")
        self.selector_fails: set[str] = set()
        self.body = ""
        self.evaluate_error: Exception | None = None
        self.content_error: Exception | None = None
        self.button_text_override: str | None = None
        self.keys: list[str] = []
        self.keyboard = _Keyboard(self)
        self.download_error: Exception | None = None

    async def query_selector_all(self, selector: str) -> list[Any]:
        elements = []
        for node in Selector(text=self.body).css(selector):
            hidden = "hidden" in node.attrib or "display:none" in node.attrib.get("style", "").replace(" ", "")
            elements.append(_Element(not hidden))
        return elements

    def locator(self, selector: str) -> Any:
        return _Locator(self, selector)

    async def wait_for_function(self, script: str, **_: Any) -> None:
        if "wallet?downloads=1" in script and self.wallet_wait_timeouts > 0:
            self.wallet_wait_timeouts -= 1
            raise TimeoutError

    async def goto(self, url: str, **_: Any) -> None:
        self.goto_urls.append(url)
        self.url = url + self.url_suffix
        path = url[len(BASE) :]
        body = self.pages.get(path.split("?")[0], self.pages.get("*", ""))
        if isinstance(body, list):
            body = body.pop(0) if len(body) > 1 else body[0]
        self.body = body
        if "login-redirect" in self.pages:
            self.url = BASE + "/login"

    async def title(self) -> str:
        index = min(self.title_calls, len(self.titles) - 1)
        self.title_calls += 1
        return self.titles[index]

    async def content(self) -> str:
        if self.content_error is not None:
            raise self.content_error
        return self.body

    async def wait_for_selector(self, selector: str, **_: Any) -> None:
        if any(part in selector for part in self.selector_fails):
            raise TimeoutError

    async def evaluate(self, script: str) -> Any:
        if self.evaluate_error is not None:
            raise self.evaluate_error
        return self.member

    def expect_download(self, **_: Any) -> Any:
        page = self

        class _Ctx:
            async def __aenter__(self) -> _Pending:
                return _Pending(page.download)

            async def __aexit__(self, *exc: object) -> None:
                if page.download_error is not None:
                    raise page.download_error

        return _Ctx()

    async def click(self, selector: str) -> None:
        self.clicks.append(selector)


class _Element:
    def __init__(self, visible: bool) -> None:
        self._visible = visible

    async def is_visible(self) -> bool:
        return self._visible


class _Locator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self._nodes = Selector(text=page.body).css(selector)
        self._override = page.button_text_override

    async def count(self) -> int:
        return len(self._nodes)

    async def inner_text(self) -> str:
        if self._override is not None:
            return self._override
        return " ".join(self._nodes[0].xpath("string(.)").get("").split())


class _Keyboard:
    def __init__(self, page: FakePage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        self._page.keys.append(key)


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]


def make_hub(
    tmp_path: Path, page: FakePage, *, fail: BaseException | None = None
) -> tuple[ForumHub, list[ForumLaunchOptions]]:
    seen: list[ForumLaunchOptions] = []

    def launcher(profile_dir: Path, options: ForumLaunchOptions) -> Any:
        @asynccontextmanager
        async def session() -> AsyncIterator[FakeContext]:
            if fail is not None:
                raise fail
            seen.append(options)
            yield FakeContext(page)

        return session()

    return ForumHub(tmp_path, launcher=launcher), seen


def make_browser(hub: ForumHub, sleeps: list[float] | None = None, **kw: Any) -> ForumBrowser:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return ForumBrowser(hub, base_url=BASE, proxy=None, window_mode=ForumWindowMode.OFFSCREEN, sleep=sleep, **kw)


async def test_search_and_lazy_launch_with_options(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML})
    hub, seen = make_hub(tmp_path, page)
    browser = ForumBrowser(hub, base_url=BASE + "/", proxy="http://127.0.0.1:1", window_mode=ForumWindowMode.HEADLESS)
    assert seen == []  # 没有请求前不开浏览器
    hits = await browser.search("SSIS-961")
    assert [h.resource_id for h in hits] == ["r1"]
    assert page.goto_urls == [BASE + "/search?q=SSIS%20961"]
    assert seen == [ForumLaunchOptions("http://127.0.0.1:1", ForumWindowMode.HEADLESS)]
    assert hub.lock.held
    await browser.aclose()
    assert not hub.lock.held


async def test_busy_profile_stops_task_and_failed_launch_releases_lock(tmp_path: Path) -> None:
    hub, _ = make_hub(tmp_path, FakePage({}))
    assert hub.lock.try_acquire()
    with pytest.raises(ForumStopped) as busy:
        await make_browser(hub).search("X-1")
    assert busy.value.reason is StopReason.BROWSER_BUSY
    hub.lock.release()
    broken, _ = make_hub(tmp_path, FakePage({}), fail=RuntimeError("no display"))
    with pytest.raises(ForumStopped) as unavailable:
        await make_browser(broken).search("X-1")
    assert unavailable.value.reason is StopReason.BROWSER_UNAVAILABLE
    assert not broken.lock.held


async def test_challenge_wait_passes_then_gives_up(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML}, titles=["Just a moment...", "Just a moment...", "論壇"])
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    assert await make_browser(hub, sleeps).search("SSIS-961")
    assert sleeps == [CHALLENGE_POLL_S, CHALLENGE_POLL_S]

    stuck = FakePage({"/search": SEARCH_HTML}, titles=["安全驗證"])
    hub2, _ = make_hub(tmp_path, stuck)
    slept: list[float] = []
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub2, slept).search("SSIS-961")
    assert raised.value.reason is StopReason.CHALLENGE_REQUIRED
    assert sum(slept) == CHALLENGE_WAIT_S


async def test_redirect_to_login_page_stops_with_login_required(tmp_path: Path) -> None:
    page = FakePage({"login-redirect": "", "*": "<html></html>"})
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).search("SSIS-961")
    assert raised.value.reason is StopReason.LOGIN_REQUIRED


async def test_empty_search_distinguishes_logged_out_from_no_results(tmp_path: Path) -> None:
    empty = '<div class="search-results" aria-busy="false"></div>'
    page = FakePage({"/search": empty})
    hub, _ = make_hub(tmp_path, page)
    first = make_browser(hub)
    assert await first.search("ZZZ-001") == []  # 会员接口说已登录: 真的没有结果
    await first.aclose()
    page.member = {"status": 401, "challenge": False, "body": None}
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).search("ZZZ-001")
    assert raised.value.reason is StopReason.LOGIN_REQUIRED
    hub.lock.release()
    page.member = {"status": 403, "challenge": True, "body": None}
    with pytest.raises(ForumStopped) as challenged:
        await make_browser(hub).search("ZZZ-001")
    assert challenged.value.reason is StopReason.CHALLENGE_REQUIRED


async def test_search_login_prompt_text_stops(tmp_path: Path) -> None:
    page = FakePage({"/search": "<p>請先登入</p>"})
    page.selector_fails = {"search-results"}
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).search("ZZZ-001")
    assert raised.value.reason is StopReason.LOGIN_REQUIRED


async def test_search_timeout_while_logged_in_is_item_failure(tmp_path: Path) -> None:
    page = FakePage({"/search": "<html></html>"})
    page.selector_fails = {"search-results"}
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).search("ZZZ-001")
    assert raised.value.category == "search_timeout"


COOLDOWN_HTML = '<div class="search-results" aria-busy="false"><p>搜尋太頻繁，請稍後再試，還需等待 {n} 秒</p></div>'
COOLDOWN_NO_SECONDS_HTML = (
    '<div class="search-results" aria-busy="false"><p>搜尋太頻繁，請稍後再試 (需等待數秒)</p></div>'
)


async def test_search_replaces_hyphen_with_space_and_searches_once(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML})
    hub, _ = make_hub(tmp_path, page)
    hits = await make_browser(hub).search("SSIS-961")
    assert [h.resource_id for h in hits] == ["r1"]  # 标题里带 - 的帖照样认得 (匹配在执行器里)
    assert page.goto_urls == [BASE + "/search?q=SSIS%20961"]


async def test_cooldown_waits_page_seconds_plus_margin_and_retries_once(tmp_path: Path) -> None:
    page = FakePage({"/search": [COOLDOWN_HTML.format(n=40), SEARCH_HTML]})
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    hits = await make_browser(hub, sleeps).search("SSIS-961")
    assert [h.resource_id for h in hits] == ["r1"]
    assert sleeps == [45.0]
    assert len(page.goto_urls) == 2


async def test_cooldown_without_seconds_uses_default(tmp_path: Path) -> None:
    page = FakePage({"/search": [COOLDOWN_NO_SECONDS_HTML, SEARCH_HTML]})
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    await make_browser(hub, sleeps, search_cooldown_default_s=77).search("SSIS-961")
    assert sleeps == [77]


async def test_cooldown_wait_is_capped(tmp_path: Path) -> None:
    page = FakePage({"/search": [COOLDOWN_HTML.format(n=900), SEARCH_HTML]})
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    await make_browser(hub, sleeps, search_cooldown_max_s=180).search("SSIS-961")
    assert sleeps == [180]


async def test_cooldown_twice_fails_item_and_is_not_no_results(tmp_path: Path) -> None:
    page = FakePage({"/search": COOLDOWN_HTML.format(n=30)})
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).search("SSIS-961")
    assert raised.value.category == "search_cooldown"
    assert len(page.goto_urls) == 2  # 只重试一次


async def test_cooldown_shown_on_timeout_is_recognised(tmp_path: Path) -> None:
    page = FakePage({"/search": [COOLDOWN_HTML.format(n=20), SEARCH_HTML]})
    page.selector_fails = {"search-results"}
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    with pytest.raises(ItemFailed) as raised:  # 第二次也是超时 (假页面一直超时), 但不能是 search_timeout 之外的误判
        await make_browser(hub, sleeps).search("SSIS-961")
    assert sleeps == [25.0]
    assert raised.value.category == "search_timeout"


async def test_http_429_is_cooldown_with_retry_after(tmp_path: Path) -> None:
    class Resp:
        def __init__(self, status: int) -> None:
            self.status = status
            self.headers = {"retry-after": "50"}

    page = FakePage({"/search": SEARCH_HTML})
    responses = [Resp(429), Resp(200)]
    original = page.goto

    async def goto(url: str, **kw: Any) -> Any:
        await original(url, **kw)
        return responses.pop(0)

    page.goto = goto  # type: ignore[method-assign]
    hub, _ = make_hub(tmp_path, page)
    sleeps: list[float] = []
    assert await make_browser(hub, sleeps).search("SSIS-961")
    assert sleeps == [55.0]


async def test_min_interval_between_searches(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML})
    hub, _ = make_hub(tmp_path, page)
    now = [100.0]
    sleeps: list[float] = []
    browser = make_browser(hub, sleeps, search_min_interval_s=30, clock=lambda: now[0])
    await browser.search("SSIS-961")
    assert sleeps == []  # 第一次不等
    now[0] = 110.0
    await browser.search("SSIS-962")
    assert sleeps == [20.0]
    now[0] = 200.0
    await browser.search("SSIS-963")
    assert sleeps == [20.0]  # 已隔够久


async def test_wallet_parsed_or_reports_login(tmp_path: Path) -> None:
    page = FakePage({"/passes": WALLET_HTML})
    hub, _ = make_hub(tmp_path, page)
    first = make_browser(hub)
    wallet = await first.fetch_wallet()
    await first.aclose()
    assert wallet.boards["b1"].daily_limit == 55
    page.pages["/passes"] = "<p>請先登入</p>"
    with pytest.raises(ForumStopped):
        await make_browser(hub).fetch_wallet()
    hub.lock.release()
    page.pages["/passes"] = "<p>改版了</p>"
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).fetch_wallet()
    assert raised.value.category == "wallet_unparsed"


async def test_download_clicks_first_attachment_once_and_sanitizes_name(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    hub, _ = make_hub(tmp_path, page)
    dest = tmp_path / "dl"
    result = await make_browser(hub).download("r1", dest, allow=lambda _page: True)
    assert page.clicks == ['section#thread-attachments article.attachment[data-slot-id="s1"] .file-get button']
    assert result.path is not None and result.path.parent == dest and result.path.name == "evil.zip"
    assert result.path.read_bytes() == b"zipdata" and result.page.remaining == 5


async def test_download_not_allowed_does_not_click(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    hub, _ = make_hub(tmp_path, page)
    result = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: False)
    assert result.path is None and page.clicks == []


async def test_download_rejects_oversize_and_missing_attachment(tmp_path: Path) -> None:
    big = RESOURCE_HTML.replace("1 KB", "11 MB")
    hub, _ = make_hub(tmp_path, FakePage({"/resources/r1": big}))
    declared = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert declared.path is None and declared.rejected == "attachment_too_large" and not declared.charged
    empty = '<section id="thread-attachments"></section>'
    hub2, _ = make_hub(tmp_path, FakePage({"/resources/r1": empty}))
    with pytest.raises(ItemFailed) as none:
        await make_browser(hub2).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert none.value.category == "no_attachment"


async def test_actual_file_over_limit_is_deleted_and_terminal(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    page.download = FakeDownload("big.zip", b"x" * (MAX_ATTACHMENT_BYTES + 1))
    hub, _ = make_hub(tmp_path, page)
    result = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert result.path is None and result.rejected == "attachment_too_large" and result.charged
    assert not (tmp_path / "dl" / "big.zip").exists()
    assert page.clicks  # 点过一次下载 (站方已扣次数)


async def test_cancel_while_closing_a_failed_launch_still_releases_the_lock(tmp_path: Path) -> None:
    hub, _ = make_hub(tmp_path, FakePage({}), fail=RuntimeError("no display"))
    browser = make_browser(hub)

    async def cancelled_close(stack: Any) -> None:
        raise asyncio.CancelledError

    import amane.forum.browser as module

    original = module._close_quietly
    module._close_quietly = cancelled_close  # type: ignore[assignment]
    try:
        with pytest.raises(asyncio.CancelledError):
            await browser.search("X-1")
    finally:
        module._close_quietly = original
    assert not hub.lock.held


async def test_download_unsafe_slot_id_is_rejected(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML.replace('data-slot-id="s1"', "data-slot-id='s1\"] x'")})
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert raised.value.category == "bad_attachment_id"
    assert page.clicks == []


@pytest.mark.parametrize("window_mode", list(ForumWindowMode))
@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:9"])
@pytest.mark.asyncio(loop_scope="function")
async def test_launch_options_follow_proxy_and_window_mode(
    tmp_path: Path, proxy: str | None, window_mode: ForumWindowMode
) -> None:
    hub, seen = make_hub(tmp_path, FakePage({"/search": SEARCH_HTML}))
    browser = ForumBrowser(hub, base_url=BASE, proxy=proxy, window_mode=window_mode)
    await browser.search("SSIS-961")
    await browser.aclose()
    assert seen == [ForumLaunchOptions(proxy, window_mode)]


@pytest.mark.parametrize("base", ["https://a.invalid", "https://b.invalid/"])
@pytest.mark.asyncio(loop_scope="function")
async def test_base_url_decides_the_visited_address(tmp_path: Path, base: str) -> None:
    page = FakePage({"/search": SEARCH_HTML})
    page.url = base
    hub, _ = make_hub(tmp_path, page)
    browser = ForumBrowser(hub, base_url=base, proxy=None, window_mode=ForumWindowMode.OFFSCREEN)
    await browser.search("SSIS-961")
    await browser.aclose()
    assert page.goto_urls == [base.rstrip("/") + "/search?q=SSIS%20961"]


class _TargetClosedError(Exception):
    """名字与 playwright 的 ``TargetClosedError`` 一致 (浏览器 / 页面被关掉)."""


_TargetClosedError.__name__ = "TargetClosedError"


async def test_cancelled_launch_releases_the_profile_lock(tmp_path: Path) -> None:
    hub, _ = make_hub(tmp_path, FakePage({}), fail=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await make_browser(hub).search("X-1")
    assert not hub.lock.held  # 启动途中被取消也要放锁, 否则配置目录一直占着


async def test_member_check_errors_are_item_failures_not_login_loss(tmp_path: Path) -> None:
    empty = '<div class="search-results" aria-busy="false"></div>'
    page = FakePage({"/search": empty})
    hub, _ = make_hub(tmp_path, page)
    page.evaluate_error = RuntimeError("Execution context was destroyed")
    first = make_browser(hub)
    with pytest.raises(ItemFailed) as raised:
        await first.search("ZZZ-001")
    assert raised.value.category == "member_check_failed"
    await first.aclose()
    for odd in ({"status": 0, "challenge": False, "body": None}, {"status": 502, "challenge": False, "body": None}):
        page.evaluate_error = None
        page.member = odd
        browser = make_browser(hub)
        with pytest.raises(ItemFailed):
            await browser.search("ZZZ-001")
        await browser.aclose()


async def test_member_200_without_id_is_explicit_logout(tmp_path: Path) -> None:
    page = FakePage({"/search": '<div class="search-results" aria-busy="false"></div>'})
    page.member = {"status": 200, "challenge": False, "body": {"id": None}}
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).search("ZZZ-001")
    assert raised.value.reason is StopReason.LOGIN_REQUIRED


async def test_page_content_failures_are_item_failures_or_browser_gone(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML, "/passes": WALLET_HTML})
    hub, _ = make_hub(tmp_path, page)
    browser = make_browser(hub)
    page.content_error = RuntimeError("navigating")
    with pytest.raises(ItemFailed) as raised:
        await browser.search("SSIS-961")
    assert raised.value.category == "page_content_failed"
    with pytest.raises(ItemFailed):
        await browser.fetch_wallet()
    page.content_error = _TargetClosedError("closed")
    with pytest.raises(ForumStopped) as gone:
        await browser.search("SSIS-961")
    assert gone.value.reason is StopReason.BROWSER_UNAVAILABLE


async def test_paid_attachment_is_never_clicked(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": PAID_HTML})
    hub, _ = make_hub(tmp_path, page)
    result = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert result.rejected == "paid_attachment" and result.path is None and not result.charged
    assert page.clicks == []


async def _download_ignoring_failure(tmp_path: Path, page: FakePage, **kw: Any) -> Any:
    hub, _ = make_hub(tmp_path, page)
    try:
        return await make_browser(hub).download("r1", tmp_path / "dl", allow=kw.get("allow", lambda _page: True))
    except ItemFailed as failure:
        return failure


@pytest.mark.parametrize(
    "button",
    ["下載 4 點", "購買下載（4 點）", "使用點數下載", "4 點數下載", "4 积分下载", "4 點下載", "下載"],
)
async def test_price_table_saying_quota_free_does_not_make_other_buttons_free(tmp_path: Path, button: str) -> None:
    html = RESOURCE_HTML.replace("<span>按次數下載</span>", f"<span>{button}</span>")
    assert "額度免費" in html  # 价目表里仍写着额度免费
    page = FakePage({"/resources/r1": html})
    outcome = await _download_ignoring_failure(tmp_path, page)
    assert page.clicks == []
    assert (
        getattr(outcome, "rejected", None) == "paid_attachment" or getattr(outcome, "category", "") == "quota_unknown"
    )


async def test_unknown_cost_is_not_clicked_and_not_marked_downloaded(tmp_path: Path) -> None:
    no_quota = RESOURCE_HTML.replace('<div class="attach-quota"><span>本版今日剩餘</span><b>5 次</b></div>', "")
    page = FakePage({"/resources/r1": no_quota})
    outcome = await _download_ignoring_failure(tmp_path, page)
    assert isinstance(outcome, ItemFailed) and outcome.category == "quota_unknown" and page.clicks == []
    bare = RESOURCE_HTML.replace("按次數下載", "下載").replace("額度免費", "")
    page2 = FakePage({"/resources/r1": bare})
    outcome2 = await _download_ignoring_failure(tmp_path, page2)
    assert isinstance(outcome2, ItemFailed) and outcome2.category == "quota_unknown" and page2.clicks == []


async def test_two_buttons_are_not_clicked(tmp_path: Path) -> None:
    html = RESOURCE_HTML.replace(
        '</div><div class="price-tiers">', '<button>按次數下載</button></div><div class="price-tiers">'
    )
    assert html.count("<button>") == 2
    page = FakePage({"/resources/r1": html})
    outcome = await _download_ignoring_failure(tmp_path, page)
    assert isinstance(outcome, ItemFailed) and page.clicks == []


async def test_same_slot_outside_the_attachment_section_is_never_clicked(tmp_path: Path) -> None:
    decoy = (
        '<article class="attachment" data-slot-id="s1"><div class="file-get"><button>4 點下載</button></div></article>'
    )
    page = FakePage({"/resources/r1": decoy + RESOURCE_HTML})
    hub, _ = make_hub(tmp_path, page)
    await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert page.clicks == [SCOPED]


SCOPED = 'section#thread-attachments article.attachment[data-slot-id="s1"] .file-get button'


async def test_remaining_zero_without_bold_tag_skips_by_quota_before_paid_check(tmp_path: Path) -> None:
    html = RESOURCE_HTML.replace("<b>5 次</b>", "0 次")
    page = FakePage({"/resources/r1": html})
    result = await _download_ignoring_failure(tmp_path, page)
    assert result.path is None and result.rejected is None and page.clicks == []
    paid_zero = PAID_HTML.replace(
        '<section id="thread-attachments">',
        '<section id="thread-attachments"><div class="attach-quota">本版今日剩餘 0 次</div>',
    )
    page2 = FakePage({"/resources/r1": paid_zero})
    result2 = await _download_ignoring_failure(tmp_path, page2)
    assert result2.path is None and result2.rejected is None  # 剩余 0 排在付费判断之前: 按配额跳过


async def test_remaining_text_without_a_number_is_unknown(tmp_path: Path) -> None:
    html = RESOURCE_HTML.replace("<b>5 次</b>", "<b>很多</b>")
    page = FakePage({"/resources/r1": html})
    outcome = await _download_ignoring_failure(tmp_path, page)
    assert isinstance(outcome, ItemFailed) and outcome.category == "quota_unknown" and page.clicks == []


async def test_first_free_attachment_is_judged_and_clicked_as_the_same_slot(tmp_path: Path) -> None:
    second = RESOURCE_HTML.split("<article")[1].replace('data-slot-id="s1"', 'data-slot-id="s2"')
    paid_first = (
        '<article class="attachment" data-slot-id="s0"><div class="file-get"><button>4 點下載</button></div></article>'
    )
    html = RESOURCE_HTML.replace("<article", paid_first + "<article", 1)
    assert second
    page = FakePage({"/resources/r1": html})
    hub, _ = make_hub(tmp_path, page)
    await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert page.clicks == [SCOPED]  # 第一个付费的不点, 点第二个 (s1)


async def test_button_text_changing_before_click_is_not_clicked(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    page.button_text_override = "4 點下載"
    result = await _download_ignoring_failure(tmp_path, page)
    # 静态解析说免费、实时按钮却是付费: 判断不了 (不点, 不记付费终态)
    assert isinstance(result, ItemFailed) and result.category == "quota_unknown" and page.clicks == []
    page2 = FakePage({"/resources/r1": RESOURCE_HTML})
    page2.button_text_override = ""
    outcome = await _download_ignoring_failure(tmp_path, page2)
    assert isinstance(outcome, ItemFailed) and page2.clicks == []


async def test_paid_attachment_without_quota_block_is_terminal_even_if_not_allowed(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": PAID_HTML})
    result = await _download_ignoring_failure(tmp_path, page, allow=lambda _page: False)
    assert result.rejected == "paid_attachment" and page.clicks == []


async def test_waits_for_button_text_before_reading(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML})
    waited: list[str] = []

    async def wait_for_function(script: str, **_: Any) -> None:
        waited.append(script)

    page.wait_for_function = wait_for_function  # type: ignore[method-assign]
    await _download_ignoring_failure(tmp_path, page)
    assert any(".file-get button" in script for script in waited)


@pytest.mark.parametrize(
    ("dialog_html", "escaped"),
    [
        ('<div role="dialog">确认购买</div>', True),
        ("<dialog open>确认</dialog>", True),
        ('<div role="alertdialog">x</div>', True),
        ('<div aria-modal="true">x</div>', True),
        ("<dialog>常驻但关着</dialog>", False),
        ('<div role="dialog" hidden>x</div>', False),
        ('<div role="dialog" style="display: none">x</div>', False),
        ("", False),
    ],
)
async def test_dialog_after_click_is_escaped_only_when_visible(tmp_path: Path, dialog_html: str, escaped: bool) -> None:
    page = FakePage({"/resources/r1": RESOURCE_HTML + dialog_html})
    page.download_error = TimeoutError()
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert raised.value.category == "download_failed"
    assert page.keys == (["Escape"] if escaped else [])
    assert len(page.clicks) == 1  # 只有最初那一次点击, 弹窗里什么也没点


BODY_HASH = "a" * 40
REPLY_HASH = "c" * 40
BODY_HTML = f"""<nav><a href="magnet:?xt=urn:btih:{"d" * 40}">导航里的链接</a></nav>
<div class="post-list"><article class="post" id="first-post"><div class="post-content">
<div class="post-text"><div class="protected-text discuz-body"><div class="body-download-label"><span>下載地址：</span></div>
<div class="discuz-code-box"><pre><code><span>magnet:?xt=urn:btih:{BODY_HASH}&amp;dn=ABC-001</span></code></pre></div></div></div>
<div class="author-signature"><span>magnet:?xt=urn:btih:{"e" * 40}</span></div></div></article>
<article class="post" id="reply-2"><div class="post-text">回复 magnet:?xt=urn:btih:{REPLY_HASH}</div></article></div>"""


async def test_post_without_attachment_section_returns_body_links_without_clicking(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": BODY_HTML})
    page.selector_fails = {"thread-attachments"}
    hub, _ = make_hub(tmp_path, page)
    result = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: False)
    assert result.path is None and result.rejected is None and page.clicks == []
    assert result.body_text is not None
    assert BODY_HASH in result.body_text
    assert REPLY_HASH not in result.body_text  # 回复不收
    assert "d" * 40 not in result.body_text and "e" * 40 not in result.body_text  # 导航与签名不收


async def test_post_without_attachment_and_without_body_links_is_no_attachment(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": "<article id='first-post'><div class='post-text'>没有链接</div></article>"})
    page.selector_fails = {"thread-attachments"}
    hub, _ = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed) as raised:
        await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert raised.value.category == "no_attachment"


async def test_empty_attachment_section_also_falls_back_to_body(tmp_path: Path) -> None:
    html = '<section id="thread-attachments"></section>' + BODY_HTML
    page = FakePage({"/resources/r1": html})
    hub, _ = make_hub(tmp_path, page)
    result = await make_browser(hub).download("r1", tmp_path / "dl", allow=lambda _page: True)
    assert result.body_text is not None and BODY_HASH in result.body_text and page.clicks == []


NO_PERMISSION_HTML = PAID_HTML.replace("<span>4 點下載</span>", "<span>無下載資格</span>").replace("原價 <s>8</s>", "")


async def test_no_permission_button_is_a_terminal_result_and_never_clicked(tmp_path: Path) -> None:
    page = FakePage({"/resources/r1": NO_PERMISSION_HTML})
    result = await _download_ignoring_failure(tmp_path, page)
    assert result.rejected == "no_permission" and result.path is None and page.clicks == []
    upgrade = FakePage({"/resources/r1": NO_PERMISSION_HTML.replace("無下載資格", "升級")})
    result2 = await _download_ignoring_failure(tmp_path, upgrade)
    assert result2.rejected == "no_permission" and upgrade.clicks == []
    mixed = FakePage({"/resources/r1": NO_PERMISSION_HTML.replace("無下載資格", "升級會員後按次數下載")})
    result3 = await _download_ignoring_failure(tmp_path, mixed)  # 又写「按次數下載」又带升级: 判断不了
    assert isinstance(result3, ItemFailed) and result3.category == "quota_unknown" and mixed.clicks == []


async def test_paid_evidence_only_in_file_info_is_unknown_not_paid(tmp_path: Path) -> None:
    html = PAID_HTML.replace("<span>4 點下載</span>", "<span>下載</span>")  # 原價只在文件信息行, 按鈕本身没写付费
    page = FakePage({"/resources/r1": html})
    outcome = await _download_ignoring_failure(tmp_path, page)
    assert isinstance(outcome, ItemFailed) and outcome.category == "quota_unknown" and page.clicks == []


async def test_several_attachments_need_paid_buttons_on_all_of_them_for_the_paid_verdict(tmp_path: Path) -> None:
    paid = (
        '<article class="attachment" data-slot-id="%s"><div class="file-get"><button>4 點下載</button></div></article>'
    )
    unknown = '<article class="attachment" data-slot-id="u"><div class="file-get"><button>下載</button></div></article>'
    all_paid = '<section id="thread-attachments">' + paid % "p1" + paid % "p2" + "</section>"
    page = FakePage({"/resources/r1": all_paid})
    result = await _download_ignoring_failure(tmp_path, page)
    assert result.rejected == "paid_attachment"
    mixed = '<section id="thread-attachments">' + paid % "p1" + unknown + "</section>"
    page2 = FakePage({"/resources/r1": mixed})
    outcome = await _download_ignoring_failure(tmp_path, page2)
    assert isinstance(outcome, ItemFailed) and outcome.category == "quota_unknown" and page2.clicks == []


CHALLENGE_PAGE = (
    "<html><head><title>x</title></head><body><script>var a=document.createElement('script');"
    "a.src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=1';</script></body></html>"
)
BIG_PAGE_WITH_WIDGET = '<input type="hidden" name="cf-turnstile-response" id="cf-chl-widget-x_response">' + "x" * 60_000


@pytest.mark.parametrize(
    ("titles", "suffix", "page"),
    [
        (["論壇"], "?__cf_chl_rt_tk=abc", SEARCH_HTML),  # 链接带 __cf_chl
        (["論壇"], "", CHALLENGE_PAGE),  # HTML 带挑战标记
        (["しばらくお待ちください…"], "", SEARCH_HTML),  # 日文标题
        (["Attention Required! | Cloudflare"], "", SEARCH_HTML),
    ],
    ids=["url", "html", "title-ja", "title-en"],
)
async def test_unrecognised_challenge_pages_are_waited_on_then_stop(
    tmp_path: Path, titles: list[str], suffix: str, page: str
) -> None:
    fake = FakePage({"/search": page}, titles=titles)
    fake.url_suffix = suffix
    hub, _ = make_hub(tmp_path, fake)
    slept: list[float] = []
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub, slept).search("SSIS-961")
    assert raised.value.reason is StopReason.CHALLENGE_REQUIRED
    assert sum(slept) == CHALLENGE_WAIT_S


async def test_real_page_with_turnstile_widget_or_jsd_script_is_not_a_challenge(tmp_path: Path) -> None:
    for html in (
        BIG_PAGE_WITH_WIDGET + SEARCH_HTML,
        "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>" + SEARCH_HTML,
    ):
        fake = FakePage({"/search": html})
        hub, _ = make_hub(tmp_path, fake)
        sleeps: list[float] = []
        browser = make_browser(hub, sleeps)
        assert await browser.search("SSIS-961")
        assert sleeps == []
        await browser.aclose()


async def test_challenge_passes_when_html_no_longer_has_markers(tmp_path: Path) -> None:
    fake = FakePage({"/search": [CHALLENGE_PAGE, SEARCH_HTML]})
    hub, _ = make_hub(tmp_path, fake)
    original = fake.content
    calls = 0

    async def content() -> str:
        nonlocal calls
        calls += 1
        if calls == 3:  # 挑战过了: 页面换成了正常内容
            fake.body = SEARCH_HTML
        return await original()

    fake.content = content  # type: ignore[method-assign]
    sleeps: list[float] = []
    assert await make_browser(hub, sleeps).search("SSIS-961")
    assert sleeps == [CHALLENGE_POLL_S, CHALLENGE_POLL_S]


async def test_wallet_retries_once_after_first_wait_times_out(tmp_path: Path) -> None:
    fake = FakePage({"/passes": ["<html>loading</html>", WALLET_HTML]})
    fake.wallet_wait_timeouts = 1
    hub, _ = make_hub(tmp_path, fake)
    wallet = await make_browser(hub).fetch_wallet()
    assert wallet.boards["b1"].daily_limit == 55
    assert fake.goto_urls == [BASE + "/passes", BASE + "/passes"]  # 重新打开了一次


async def test_wallet_challenge_not_passed_on_retry_stops_task(tmp_path: Path) -> None:
    fake = FakePage({"/passes": "<html>x</html>"})
    fake.wallet_wait_timeouts = 2
    fake.url_suffix = "?__cf_chl_rt_tk=abc"
    hub, _ = make_hub(tmp_path, fake)
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).fetch_wallet()
    assert raised.value.reason is StopReason.CHALLENGE_REQUIRED


async def test_wallet_unavailable_after_two_attempts_logs_diagnostics_only(tmp_path: Path) -> None:
    from structlog.testing import capture_logs

    fake = FakePage({"/passes": "<html><body>secret-page-text</body></html>"}, titles=["秘密的标题文字"])
    fake.wallet_wait_timeouts = 2
    hub, _ = make_hub(tmp_path, fake)
    with capture_logs() as logs, pytest.raises(ItemFailed) as raised:
        await make_browser(hub).fetch_wallet()
    assert raised.value.category == "wallet_unparsed"
    assert len(fake.goto_urls) == 2
    entries = [e for e in logs if e["event"] == "forum wallet unavailable"]
    assert len(entries) == 1 and entries[0]["log_level"] == "warning"
    entry = entries[0]
    assert entry["title_len"] == len("秘密的标题文字")
    assert entry["url_has_cf_chl"] is False
    assert entry["html_len"] == len("<html><body>secret-page-text</body></html>")
    assert entry["challenge_marker"] is False and entry["wallet_marker"] is False
    assert "secret" not in str(entry) and "秘密" not in str(entry)


@pytest.mark.parametrize("reason", [StopReason.USER_ACTIVE, StopReason.SCREEN_LOCKED])
async def test_user_active_defers_without_launching_browser(tmp_path: Path, reason: StopReason) -> None:
    """现在不适合启动 (用户在用电脑 / 锁屏): 不启动浏览器, 抛对应的推迟原因, 锁没被占; 适合了照常启动."""
    page = FakePage({"/search": SEARCH_HTML})
    hub, seen = make_hub(tmp_path, page)
    verdict: dict[str, StopReason | None] = {"reason": reason}
    browser = make_browser(hub, blocker=lambda: verdict["reason"])
    with pytest.raises(ForumStopped) as raised:
        await browser.search("SSIS-961")
    assert raised.value.reason is reason
    assert seen == [] and page.goto_urls == [] and not hub.lock.held
    verdict["reason"] = None
    assert await browser.search("SSIS-961")
    assert len(seen) == 1
    await browser.aclose()


async def test_gate_is_held_while_challenge_shows_and_released_after(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML}, titles=["Just a moment...", "Just a moment...", "論壇"])
    hub, seen = make_hub(tmp_path, page)
    held_during_wait: list[bool] = []

    async def sleep(_seconds: float) -> None:
        held_during_wait.append(seen[0].gate.held)  # type: ignore[union-attr]

    browser = ForumBrowser(hub, base_url=BASE, proxy=None, window_mode=ForumWindowMode.OFFSCREEN, sleep=sleep)
    assert await browser.search("SSIS-961")
    gate = seen[0].gate
    assert gate is not None
    assert held_during_wait == [True, True]  # 等验证期间窗口保持在角落
    assert not gate.held  # 通过后放行 (守护把窗口挪到屏外)
    await browser.aclose()


async def test_challenge_after_release_relaunches_once_when_launchable(tmp_path: Path) -> None:
    """放行过之后又出验证页 (通行状态过期): 不挪回角落, 关浏览器在同一任务里重启一次, 重启后窗口走首次流程."""
    page = FakePage({"/search": SEARCH_HTML}, titles=["論壇"])
    hub, seen = make_hub(tmp_path, page)
    browser = make_browser(hub, blocker=lambda: None, platform="win32")
    assert await browser.search("SSIS-961")
    gate = seen[0].gate
    assert gate is not None and not gate.held and len(seen) == 1
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    assert await browser.search("SSIS-962")
    assert len(seen) == 2 and not gate.held  # 重启过一次, 重启后过了验证又放行
    # 第二次通行过期: 每个任务最多重启 1 次, 再遇到按人机验证没过停任务
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    with pytest.raises(ForumStopped) as raised:
        await browser.search("SSIS-963")
    assert raised.value.reason is StopReason.CHALLENGE_REQUIRED and len(seen) == 2
    await browser.aclose()


async def test_challenge_after_release_postpones_when_not_launchable(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML}, titles=["論壇"])
    hub, seen = make_hub(tmp_path, page)
    verdict: dict[str, StopReason | None] = {"reason": None}
    browser = make_browser(hub, blocker=lambda: verdict["reason"], platform="win32")
    assert await browser.search("SSIS-961")
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    verdict["reason"] = StopReason.USER_ACTIVE  # 通行过期时用户回来了
    with pytest.raises(ForumStopped) as raised:
        await browser.search("SSIS-962")
    assert raised.value.reason is StopReason.USER_ACTIVE
    assert len(seen) == 1  # 没有重启
    await browser.aclose()


async def test_no_relaunch_when_window_is_not_guarded(tmp_path: Path) -> None:
    """非屏外 / 非 Windows 没有守护: 放行后再遇验证页仍在原页面上等它过 (不重启)."""
    page = FakePage({"/search": SEARCH_HTML}, titles=["論壇"])
    hub, seen = make_hub(tmp_path, page)
    browser = make_browser(hub, platform="linux")
    assert await browser.search("SSIS-961")
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    assert await browser.search("SSIS-962")
    assert len(seen) == 1
    await browser.aclose()


async def test_gate_is_released_when_first_page_is_not_a_challenge(tmp_path: Path) -> None:
    hub, seen = make_hub(tmp_path, FakePage({"/search": SEARCH_HTML}))
    browser = make_browser(hub)
    assert seen == []
    assert await browser.search("SSIS-961")
    gate = seen[0].gate
    assert gate is not None and not gate.held
    await browser.aclose()


async def test_gate_is_released_when_navigation_fails(tmp_path: Path) -> None:
    """goto 失败 (还没确认是验证页): 放行, 窗口不在角落一直停着."""
    page = FakePage({"/search": SEARCH_HTML})

    async def broken_goto(url: str, **_: Any) -> None:
        raise TimeoutError

    page.goto = broken_goto  # type: ignore[method-assign]
    hub, seen = make_hub(tmp_path, page)
    with pytest.raises(ItemFailed):
        await make_browser(hub).search("SSIS-961")
    gate = seen[0].gate
    assert gate is not None and not gate.held


async def test_gate_stays_held_when_challenge_never_passes(tmp_path: Path) -> None:
    hub, seen = make_hub(tmp_path, FakePage({"/search": SEARCH_HTML}, titles=["安全驗證"]))
    with pytest.raises(ForumStopped) as raised:
        await make_browser(hub).search("SSIS-961")
    assert raised.value.reason is StopReason.CHALLENGE_REQUIRED
    gate = seen[0].gate
    assert gate is not None and gate.held  # 窗口留在角落, 直到任务关浏览器


async def test_challenge_after_a_failed_navigation_relaunches_instead_of_moving_the_window_back(tmp_path: Path) -> None:
    """goto 失败时守护已放行 (窗口在屏外); 之后再遇验证页同样走重启, 不把窗口挪回角落."""
    page = FakePage({"/search": SEARCH_HTML})
    real_goto = page.goto
    failures = {"left": 1}

    async def flaky_goto(url: str, **kw: Any) -> None:
        if failures["left"] > 0:
            failures["left"] -= 1
            raise TimeoutError
        await real_goto(url, **kw)

    page.goto = flaky_goto  # type: ignore[method-assign]
    hub, seen = make_hub(tmp_path, page)
    browser = make_browser(hub, blocker=lambda: None, platform="win32")
    with pytest.raises(ItemFailed):
        await browser.search("SSIS-961")
    gate = seen[0].gate
    assert gate is not None and not gate.held
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    assert await browser.search("SSIS-961")
    assert len(seen) == 2  # 重启了一次
    await browser.aclose()


def _flaky_launch_hub(tmp_path: Path, page: FakePage, *, fail_calls: set[int]) -> tuple[ForumHub, list[int]]:
    calls: list[int] = []

    def launcher(profile_dir: Path, options: ForumLaunchOptions) -> Any:
        calls.append(len(calls) + 1)
        number = calls[-1]

        @asynccontextmanager
        async def session() -> AsyncIterator[FakeContext]:
            if number in fail_calls:
                raise RuntimeError("profile is locked")  # 刚关的 Firefox 还没放开配置目录
            yield FakeContext(page)

        return session()

    return ForumHub(tmp_path, launcher=launcher), calls


async def test_relaunch_retries_while_the_profile_is_still_locked(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML}, titles=["論壇"])
    hub, calls = _flaky_launch_hub(tmp_path, page, fail_calls={2, 3})  # 第 1 次启动成功, 重启的头两次起不来
    sleeps: list[float] = []
    browser = make_browser(hub, sleeps, blocker=lambda: None, platform="win32", search_min_interval_s=0)
    assert await browser.search("SSIS-961")
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    assert await browser.search("SSIS-962")
    assert calls == [1, 2, 3, 4]
    assert sleeps == [2.0, 2.0]
    assert hub.lock.held  # 重启后又持有配置目录的锁
    await browser.aclose()
    assert not hub.lock.held


async def test_relaunch_gives_up_with_browser_unavailable_after_three_tries(tmp_path: Path) -> None:
    page = FakePage({"/search": SEARCH_HTML}, titles=["論壇"])
    hub, calls = _flaky_launch_hub(tmp_path, page, fail_calls={2, 3, 4, 5})
    sleeps: list[float] = []
    browser = make_browser(hub, sleeps, blocker=lambda: None, platform="win32", search_min_interval_s=0)
    assert await browser.search("SSIS-961")
    page.titles, page.title_calls = ["Just a moment...", "論壇"], 0
    with pytest.raises(ForumStopped) as raised:
        await browser.search("SSIS-962")
    assert raised.value.reason is StopReason.BROWSER_UNAVAILABLE
    assert calls == [1, 2, 3, 4] and sleeps == [2.0, 2.0]
    assert not hub.lock.held
